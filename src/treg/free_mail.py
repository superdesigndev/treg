"""Free mailbox domains, with no catalog knowledge: whether an address or a domain belongs to a mailbox
anyone can open. Pure, so routed expressions and provider plugins share them."""

from __future__ import annotations

import re
from typing import Any


def free_mail(domain: Any) -> bool:
    """True for a mailbox domain anyone can open (gmail.com, outlook.com, ...)."""
    return isinstance(domain, str) and _is_free_mail(domain.lower())


def _is_free_mail(domain: str) -> bool:
    return domain in _FREE_MAIL or _REGIONAL_MAIL.fullmatch(domain) is not None


def personal_email(v: Any) -> bool:
    """True for an address at a free mailbox (`free_mail`)."""
    return isinstance(v, str) and "@" in v and free_mail(v.rsplit("@", 1)[1].strip())


def email_domain(v: Any) -> str | None:
    if not isinstance(v, str) or "@" not in v:
        return None
    d = v.rsplit("@", 1)[1].lower()
    return None if _is_free_mail(d) else d


# yahoo.ca, hotmail.com.ar. Not outlook or live: some of those country domains are other companies'.
_REGIONAL_MAIL = re.compile(r"(?:yahoo|hotmail)\.(?:com?\.)?[a-z]{2}")
# Mailboxes anyone can open (global and regional free mail, ISP mail, common disposable and alias services):
# their domain says nothing about the person's company.
_FREE_MAIL = frozenset({
    # global free mail
    "gmail.com", "googlemail.com", "outlook.com", "hotmail.com", "live.com", "msn.com", "yahoo.com",
    "ymail.com", "rocketmail.com", "aol.com", "aim.com", "icloud.com", "me.com", "mac.com",
    "proton.me", "protonmail.com", "protonmail.ch", "pm.me", "tutanota.com", "tuta.io", "zoho.com",
    "zohomail.com", "gmx.com", "gmx.net", "mail.com", "email.com", "hey.com", "fastmail.com",
    "yandex.com", "yandex.ru", "ya.ru", "mail.ru", "inbox.ru", "list.ru", "bk.ru", "rambler.ru",
    # regional free mail
    "qq.com", "foxmail.com", "163.com", "126.com", "yeah.net", "sina.com", "sina.cn", "sohu.com",
    "aliyun.com", "139.com", "naver.com", "daum.net", "hanmail.net", "nate.com", "yahoo.co.jp",
    "yahoo.co.uk", "yahoo.fr", "yahoo.de", "yahoo.es", "yahoo.it", "yahoo.com.br", "yahoo.co.in",
    "hotmail.co.uk", "hotmail.fr", "hotmail.de", "hotmail.it", "hotmail.es", "outlook.de", "outlook.fr",
    "outlook.es", "outlook.jp", "outlook.at", "outlook.be", "outlook.cl", "outlook.co.id", "outlook.co.il",
    "outlook.co.th", "outlook.com.ar", "outlook.com.au", "outlook.com.br", "outlook.com.gr", "outlook.com.tr",
    "outlook.com.vn", "outlook.cz", "outlook.dk", "outlook.hu", "outlook.ie", "outlook.in", "outlook.it",
    "outlook.kr", "outlook.my", "outlook.ph", "outlook.pt", "outlook.sa", "outlook.sg", "outlook.sk",
    "live.at", "live.be", "live.ca", "live.cl", "live.cn", "live.co.za", "live.com.ar", "live.com.au",
    "live.com.mx", "live.com.pt", "live.de", "live.dk", "live.ie", "live.in", "live.it", "live.jp", "live.nl",
    "live.no", "live.se", "live.co.uk", "live.fr", "web.de", "gmx.de", "gmx.at", "gmx.ch",
    "t-online.de", "freenet.de", "orange.fr", "wanadoo.fr", "free.fr", "laposte.net", "sfr.fr",
    "libero.it", "virgilio.it", "tiscali.it", "seznam.cz", "wp.pl", "onet.pl", "o2.pl", "interia.pl",
    "uol.com.br", "bol.com.br", "terra.com.br", "rediffmail.com",
    # ISP mail
    "comcast.net", "verizon.net", "att.net", "sbcglobal.net", "bellsouth.net", "cox.net", "charter.net",
    "earthlink.net", "optonline.net", "btinternet.com", "sky.com", "virginmedia.com", "talktalk.net",
    "shaw.ca", "rogers.com", "sympatico.ca", "bigpond.com", "optusnet.com.au", "xtra.co.nz",
    # disposable
    "mailinator.com", "guerrillamail.com", "10minutemail.com", "temp-mail.org", "tempmail.com",
    "yopmail.com", "trashmail.com", "sharklasers.com", "getnada.com", "dispostable.com",
    "maildrop.cc", "throwawaymail.com", "mohmal.com", "emailondeck.com", "fakeinbox.com",
    # forwarding aliases: a real company's site, but anyone can get an address there
    "duck.com", "privaterelay.appleid.com", "mozmail.com", "relay.firefox.com", "simplelogin.com",
    "simplelogin.co", "simplelogin.fr", "slmail.me", "aleeas.com", "8alias.com", "addy.io", "anonaddy.com",
    "anonaddy.me", "passmail.net", "passmail.com", "passinbox.com", "33mail.com",
})
