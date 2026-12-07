"""x402 v2 `exact` (EIP-3009) through `pympp`'s x402 support and an HTTP facilitator, and the
`sign-in-with-x` (SIWX) extension, with which a wallet proves its address and pays nothing."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit

import httpx

from . import Lookup, Offer, PaymentRejected, Settlement, Unconfirmed, Verified
from .evm import AUTHORIZATION_USED_TOPIC, Chain, ChainUnavailable, moved, topic_address

PUBLIC_RPC = {"eip155:8453": "https://mainnet.base.org", "eip155:84532": "https://sepolia.base.org"}
STRIPE_NETWORK = {"eip155:8453": "base", "eip155:84532": "base"}
# Tempo's facilitator: a payment that asks for this binding lets the buyer commit its EIP-3009
# nonce to `tempoSettlement`, which the signature does not cover; the facilitator then refuses to
# pay that authorization out anywhere else. Buyers that do not bind still pay.
TEMPO_SETTLEMENT = "tempoSettlement"
TEMPO_BINDING = {"tempoSettlementBinding": "nonce-v1"}
# The answers after which Tempo's record of the payout may be trusted while it is still pending:
# the transfer settled (now or by an earlier settle of the same payment).
TEMPO_SETTLED = "payment_conflict"
# Block timestamps and our clock disagree a little; this is the margin around the window.
EXPIRY_GRACE = timedelta(seconds=60)

SIGNATURE_HEADER = "payment-signature"
LEGACY_HEADER = "x-payment"  # x402 v1; refused, but still consumed so it never reaches upstream
SIWX_HEADER = "sign-in-with-x"
CONSUMED_HEADERS = (SIGNATURE_HEADER, LEGACY_HEADER, SIWX_HEADER)
# `presented` marks a SIWX proof so `verify` can tell it from a payment.
SIWX_MARK = "siwx "


class X402Rail:
    protocol = "x402"
    consumed_headers = CONSUMED_HEADERS
    deferrable_payments = True

    def __init__(self, *, pay_to: str, network: str, asset: str, asset_name: str,
                 asset_version: str, facilitator_url: str, max_timeout_s: int,
                 rpc_url: str = "", cdp_api_key_id: str = "", cdp_api_key_secret: str = "",
                 tempo_settlement: str = "", tempo_api_key: str = "",
                 facilitator=None, chain: Chain | None = None, block_tag: str = "finalized",
                 origin: str = "", http: httpx.AsyncClient | None = None) -> None:
        self.network = network
        self._chain_id = int(network.split(":", 1)[1])
        # SIWX proofs name the public origin, never the request's Host, which a caller controls.
        self._origin = origin.rstrip("/")
        self._domain = (urlsplit(self._origin).hostname or "") if self._origin else ""
        self._block_tag = block_tag
        self.pay_to = pay_to.lower()
        # Through Tempo's facilitator the money lands on Tempo, and Stripe records the payout there.
        self._tempo_settlement = tempo_settlement
        # Tempo's facilitator settles the same payment again with the same answer, so every payment
        # is settled, a wallet proves itself with SIWX, and a lost answer is resolved by settling
        # the kept payment again: no chain reader.
        self.deferrable_payments = not tempo_settlement
        self._facilitator_url = facilitator_url.rstrip("/")
        self._tempo_headers = {"tempo-api-key": tempo_api_key} if tempo_settlement else {}
        self._http = http
        self.stripe_network = "tempo" if tempo_settlement else STRIPE_NETWORK.get(network)
        url = rpc_url or ("" if tempo_settlement else PUBLIC_RPC.get(network, ""))
        self._chain = chain or (Chain(url) if url else None)
        self._pay_to = pay_to
        self._asset = asset
        self._extra = {"name": asset_name, "version": asset_version}
        if tempo_settlement:
            self._extra |= {TEMPO_SETTLEMENT: tempo_settlement, **TEMPO_BINDING}
        self._max_timeout_s = max_timeout_s
        if facilitator is None:
            from mpp.x402 import HttpFacilitator

            auth = None
            if cdp_api_key_id:
                from mpp.x402.cdp import create_cdp_auth_headers

                auth = create_cdp_auth_headers(cdp_api_key_id, cdp_api_key_secret)
            facilitator = HttpFacilitator(facilitator_url, headers=self._tempo_headers,
                                          create_auth_headers=auth)
        self._facilitator = facilitator

    def presented(self, headers: Mapping[str, str]) -> str | None:
        if headers.get(LEGACY_HEADER) and not headers.get(SIGNATURE_HEADER):
            return LEGACY_HEADER
        if payment := headers.get(SIGNATURE_HEADER):
            return payment
        proof = headers.get(SIWX_HEADER)
        return SIWX_MARK + proof if proof else None

    def proves(self, offer: Offer) -> bool:
        # Clients sign SIWX only for the host they called (pympp's and mppx's SiwxTransport).
        return bool(self._domain) and offer.host == self._domain

    def _requirements(self, offer: Offer) -> dict:
        return self._requirements_for(offer.amount_micro)

    def _requirements_for(self, amount_micro: int, *, pay_to: str = "",
                          settlement: str = "") -> dict:
        extra = dict(self._extra)
        if settlement:
            extra[TEMPO_SETTLEMENT] = settlement
        return {"scheme": "exact", "network": self.network, "asset": self._asset,
                "amount": str(amount_micro), "payTo": pay_to or self._pay_to,
                "maxTimeoutSeconds": self._max_timeout_s, "extra": extra}

    async def challenge(self, offer: Offer, *, pay: bool = True,
                        prove: bool = False) -> list[tuple[str, str]]:
        from mpp.x402 import encode_payment_required
        from mpp.x402.siwx import EXTENSION_KEY, create_extension

        prove = prove and self.proves(offer)
        if not (pay or prove):
            return []
        # x402 requires a non-empty `accepts`; a route that takes only a proof still lists it,
        # and refuses the payment.
        required = {"x402Version": 2, "error": "payment required",
                    "resource": {"url": offer.resource_url, "description": offer.description},
                    "accepts": [self._requirements(offer)]}
        if prove:
            required["extensions"] = {EXTENSION_KEY: create_extension(
                chain_id=self._chain_id, origin=self._origin, url=offer.resource_url)}
        return [("PAYMENT-REQUIRED", encode_payment_required(required))]

    async def _verify_proof(self, value: str, offer: Offer) -> Verified:
        from mpp.x402 import siwx

        try:
            payload = siwx.decode(value)
            # The nonce is claimed by treg (`agent_payments._claim_proof`), not by pympp's store.
            proven = await siwx.verify(chain_id=self._chain_id, origin=self._origin, store=None,
                                       payload=payload, claim_nonce=False)
        except siwx.InvalidProofError as exc:
            raise PaymentRejected("verification_failed", f"the SIWX proof was refused ({exc.code})") from exc
        except ValueError as exc:
            raise PaymentRejected("malformed_credential", "the SIWX proof cannot be read") from exc
        # SIWX binds only the origin; treg also binds the proof to this route and query, as an
        # MPP proof is bound.
        if payload["uri"] != offer.resource_url:
            raise PaymentRejected("invalid_challenge", "this proof was not signed for this request")
        issued = datetime.fromisoformat(payload["issuedAt"])   # `verify` has parsed it
        issued = issued if issued.tzinfo else issued.replace(tzinfo=UTC)
        expires = issued.astimezone(UTC) + timedelta(seconds=siwx.TTL_SECONDS) + EXPIRY_GRACE
        payer = proven.address.lower()
        return Verified(protocol=self.protocol, network=self.network,
                        proof_id=f"x402:{self.network}:siwx:{payer}:{payload['nonce']}",
                        payer=payer, amount_micro=0, asset="", pay_to="",
                        expires_at=expires.replace(tzinfo=None), deferrable=False, kind="proof")

    async def verify(self, credential: str, offer: Offer, *,
                     before_remote: Callable[[], Awaitable[None]] | None = None) -> Verified:
        from mpp.x402 import X402FormatError, decode_payment_signature

        if credential.startswith(SIWX_MARK):
            return await self._verify_proof(credential[len(SIWX_MARK):], offer)
        if credential == LEGACY_HEADER:
            raise PaymentRejected("unsupported_version", "only x402 version 2 is accepted")
        try:
            payload = decode_payment_signature(credential)
        except X402FormatError as exc:  # also the parent of InvalidHeaderError
            raise PaymentRejected("malformed_credential", "PAYMENT-SIGNATURE cannot be decoded") from exc
        requirements = self._requirements(offer)
        try:
            accepted = payload["accepted"]
            offered = (accepted["scheme"], accepted["network"], str(accepted["asset"]).lower(),
                       accepted["amount"], str(accepted["payTo"]).lower())
            resource_url = (payload.get("resource") or {}).get("url")
            authorization = payload["payload"].get("authorization") or {}
        except (KeyError, TypeError, AttributeError) as exc:
            raise PaymentRejected("malformed_credential", "PAYMENT-SIGNATURE is not an x402 v2 payment") from exc
        if offered != (requirements["scheme"], requirements["network"], requirements["asset"].lower(),
                       requirements["amount"], requirements["payTo"].lower()):
            raise PaymentRejected("invalid_challenge", "this payment does not match the offer")
        # The kept payment then names the payout address of its own time, which the reconciler
        # settles it again to, should the setting change meanwhile.
        if self._tempo_settlement and str((accepted.get("extra") or {}).get(TEMPO_SETTLEMENT) or
                                          "").lower() != self._tempo_settlement.lower():
            raise PaymentRejected("invalid_challenge", "this payment does not name the offer's tempoSettlement")
        if resource_url != offer.resource_url:
            raise PaymentRejected("invalid_challenge", "this payment was not issued for this request")
        sender, nonce = str(authorization.get("from") or ""), str(authorization.get("nonce") or "")
        if not sender or not nonce:
            raise PaymentRejected("malformed_credential", "the authorization names no payer or nonce")
        try:
            valid_before = datetime.fromtimestamp(int(authorization.get("validBefore")), UTC)
        except (TypeError, ValueError, OverflowError) as exc:
            raise PaymentRejected("malformed_credential", "the authorization has no validBefore") from exc
        if before_remote is not None:
            await before_remote()
        try:
            result = await self._facilitator.verify(payload, requirements)
        except Exception as exc:
            raise PaymentRejected("verification_unavailable", "the facilitator could not verify") from exc
        if not result["isValid"]:
            raise PaymentRejected("verification_failed", result.get("invalidReason") or "invalid payment")
        payer = (result.get("payer") or sender).lower()
        if payer != sender.lower():
            raise PaymentRejected("verification_failed", "the verified payer is not the signer")
        proof = f"x402:{self.network}:{self._asset.lower()}:{payer}:{nonce.lower()}"
        return Verified(protocol=self.protocol, network=self.network, proof_id=proof, payer=payer,
                        amount_micro=offer.amount_micro, asset=self._asset.lower(),
                        pay_to=self._pay_to.lower(), expires_at=valid_before.replace(tzinfo=None),
                        deferrable=self.deferrable_payments, credential=(payload, requirements),
                        retry=None if self.deferrable_payments else credential)

    async def settle(self, verified: Verified, offer: Offer) -> Settlement:
        from mpp.x402 import encode_payment_response

        payload, requirements = verified.credential
        try:
            result = await self._facilitator.settle(payload, requirements)
        except Exception as exc:
            # The facilitator may have submitted the transfer before the error reached us.
            raise PaymentRejected("settlement_unknown", "the facilitator did not answer") from exc
        transaction = result.get("transaction") or ""
        if self._tempo_settlement and transaction:
            if not _settled(result):
                # Another failure that names a transaction: the reconciler waits for the payout.
                raise PaymentRejected("settlement_unknown", result.get("errorReason") or "settlement unclear")
            await self._paid_to_us(transaction, verified.amount_micro)
            return Settlement(reference=transaction, receipt_headers=(
                ("PAYMENT-RESPONSE", encode_payment_response({**result, "success": True})),))
        if result.get("errorReason") == "settlement_pending" or (result["success"] and not transaction):
            raise PaymentRejected("settlement_unknown", "the settlement is still pending")
        if not result["success"] and transaction:
            # A failure that names a transaction may still have moved the money; the chain decides.
            raise PaymentRejected("settlement_unknown", result.get("errorReason") or "settlement unclear")
        if not result["success"]:
            raise PaymentRejected("settlement_failed", result.get("errorReason") or "settlement failed")
        return Settlement(reference=transaction,
                          receipt_headers=(("PAYMENT-RESPONSE", encode_payment_response(result)),))

    async def find(self, payment: Unconfirmed) -> Lookup:
        """EIP-3009 marks a used nonce with `AuthorizationUsed(authorizer, nonce)`; its transaction
        must then carry our transfer. The search covers only the window the authorization could
        settle in: from shortly before the payment was claimed to shortly after `validBefore`.
        Through Tempo's facilitator the kept payment is settled again instead."""
        if payment.retry is not None and self._tempo_settlement:
            return await self._settle_again(payment)
        if self._chain is None:
            return Lookup("pending", reason="no_rpc_url")
        nonce = payment.proof_id.rsplit(":", 1)[-1]
        try:
            # Only blocks at or below this head count: on `finalized`, no reorg can undo them.
            head, head_time = await self._chain.head(self._block_tag)
            start = await self._chain.block_at(payment.created_at - EXPIRY_GRACE)
            closed = head_time > payment.expires_at + EXPIRY_GRACE
            end = await self._chain.block_at(payment.expires_at + EXPIRY_GRACE) if closed else head
            logs = await self._chain.logs(
                address=payment.asset, from_block=start, to_block=end,
                topics=[AUTHORIZATION_USED_TOPIC, topic_address(payment.payer), nonce])
            receipt = (await self._chain.receipt(logs[0]["transactionHash"])) if logs else None
        except ChainUnavailable as exc:
            return Lookup("pending", reason=str(exc))
        if receipt is not None:
            tx_hash = str(receipt.get("transactionHash") or logs[0]["transactionHash"])
            if moved(receipt, asset=payment.asset, payer=payment.payer, pay_to=payment.pay_to,
                     amount=payment.amount_micro):
                return Lookup("landed", reference=tx_hash)
            return Lookup("absent", reference=tx_hash, reason="transfer_mismatch")
        if closed:
            return Lookup("absent", reason="expired_unsettled")
        return Lookup("pending", reason="not_yet_settled")

    async def _settle_again(self, payment: Unconfirmed) -> Lookup:
        """Tempo's facilitator answers a payment it already settled with the same transaction, even
        past `validBefore`, and never moves the money twice. A refusal is final only once the
        authorization has expired: until then the payer may still fund it."""
        from mpp.x402 import X402FormatError, decode_payment_signature

        try:
            payload = decode_payment_signature(payment.retry)
        except X402FormatError:
            return Lookup("absent", reason="retry_unreadable")
        try:
            # `verify` admitted it only with treg's payout terms of that time.
            accepted = payload["accepted"]
            pay_to, settlement = str(accepted["payTo"]), str(accepted["extra"][TEMPO_SETTLEMENT])
        except (KeyError, TypeError):
            return Lookup("absent", reason="retry_unreadable")
        requirements = self._requirements_for(payment.amount_micro, pay_to=pay_to, settlement=settlement)
        try:
            result = await self._facilitator.settle(payload, requirements)
        except Exception as exc:  # noqa: BLE001 - any facilitator error leaves the row for the next run
            return Lookup("pending", reason=f"facilitator unavailable: {type(exc).__name__}")
        transaction = result.get("transaction") or ""
        if transaction:
            try:
                await self._paid_to_us(transaction, payment.amount_micro, settlement,
                                       confirmed=not _settled(result))
            except PaymentRejected as exc:
                if exc.code == "settlement_unknown":
                    return Lookup("pending", reason=exc.message)
                return Lookup("absent", reference=transaction, reason="payout_mismatch")
            return Lookup("landed", reference=transaction)
        reason = result.get("errorReason") or "settlement_pending"
        expired = datetime.now(UTC).replace(tzinfo=None) > payment.expires_at + EXPIRY_GRACE
        if result.get("success") or transaction or reason == "settlement_pending" or not expired:
            return Lookup("pending", reason=reason)
        return Lookup("absent", reason=reason)

    async def _record(self, reference: str) -> tuple[str, dict | None]:
        """Tempo's stored record of the payout for the Base settlement `reference`, fixed by the
        first settle of that payment: `found`, `missing` (404), or `unavailable`."""
        url = f"{self._facilitator_url}/settlements/{reference}"
        try:
            if self._http is not None:
                response = await self._http.get(url, headers=self._tempo_headers)
            else:
                async with httpx.AsyncClient(timeout=30) as client:
                    response = await client.get(url, headers=self._tempo_headers)
        except httpx.HTTPError as exc:
            return f"facilitator unavailable: {type(exc).__name__}", None
        if response.status_code == 404:
            return "missing", None
        if response.status_code != 200:
            return f"facilitator answered {response.status_code}", None
        try:
            body = response.json()
            body["amount"], body["to"] = int(body["amount"]), str(body["to"]).lower()
            body["fee"] = int(body.get("fee") or 0)
        except (ValueError, KeyError, TypeError, AttributeError):
            return "unreadable", None
        return "found", body

    async def _paid_to_us(self, reference: str, amount_micro: int, settlement: str = "", *,
                          confirmed: bool = False) -> None:
        """A Base settlement credits the payer only when Tempo's record pays the whole amount out to
        treg's settlement address with no fee (and, with `confirmed`, has paid it). The signature
        does not cover that address, so whoever settled the payment first chose it; Tempo refuses
        to change it later (`payment_conflict`). A record that may still pay treg, or that a person
        must settle with Tempo, leaves the row `settling` (counted in `stuck`)."""
        state, record = await self._record(reference)
        if record is None:
            raise PaymentRejected("settlement_unknown", f"the payout record is not readable ({state})")
        ours = (settlement or self._tempo_settlement).lower()
        if record["to"] != ours or record["amount"] != amount_micro:
            raise PaymentRejected("settlement_failed", "this payment was paid out to another address")
        if record.get("status") == "failed":
            # The payer paid Tempo, and Tempo did not pay treg: no credit, and the row stays
            # `settling` (counted in `stuck`) for treg and Tempo to settle by hand.
            raise PaymentRejected("settlement_unknown", "payout_failed")
        if record["fee"]:
            raise PaymentRejected("settlement_unknown", "payout_fee")
        if confirmed and record.get("status") != "confirmed":
            raise PaymentRejected("settlement_unknown", f"payout_{record.get('status')}")

    async def payout(self, reference: str, amount_micro: int) -> Lookup:
        """The transaction Stripe records for a settled payment. Through Tempo's facilitator that is
        the Tempo payout of the Base settlement `reference`, once confirmed, for the whole amount
        with no fee withheld; otherwise the settlement itself."""
        if not self._tempo_settlement:
            return Lookup("landed", reference=reference)
        state, record = await self._record(reference)
        if state == "missing":
            return Lookup("pending", reason="payout_unknown")
        if record is None:
            return Lookup("pending", reason=state if state != "unreadable" else "payout_unreadable")
        status, transaction = record.get("status"), record.get("transaction")
        if status == "failed":
            return Lookup("absent", reason="payout_failed")
        if status != "confirmed" or not transaction:
            return Lookup("pending", reason=f"payout_{status}")
        if (record["to"] != self._tempo_settlement.lower() or record["amount"] != amount_micro
                or record["fee"]):
            return Lookup("absent", reference=transaction, reason="payout_mismatch")
        return Lookup("landed", reference=transaction)


def _settled(result: dict) -> bool:
    return bool(result.get("success")) or result.get("errorReason") == TEMPO_SETTLED
