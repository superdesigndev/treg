<script>
import { useDashboard } from '../state/context'
export default { setup: useDashboard }
</script>

<template>

          <!-- Two programs, one page, forked at the header: the credit referral program every user
               gets, and the invite-only cash tier behind it. A fork rather than a card under the
               referral column, because a card there read as step four of the referral program. The
               cash tier is hand-approved on purpose — hand-approval IS the anti-gaming design
               (money.md §Referrals) — so it is a form, not a self-serve toggle, and it shows to
               everyone, team or not, so a partner without a team yet can still apply. -->
<div class="pl referrals">
  <header class="pl-hero">
    <h1>{{refTab==='partner' ? 'Affiliate partner' : 'Refer a friend'}}</h1>
    <p class="pl-lede" v-if="refTab==='partner'">Revenue share, paid in cash. Reviewed applications.</p>
    <p class="pl-lede" v-else :style="ref.loaded ? null : {visibility:'hidden'}">They get {{money(ref.terms.referred_micro)}} when they add
      {{money(ref.terms.min_topup_micro)}}. You get {{money(ref.terms.referrer_micro)}},
      {{ref.terms.hold_days}} days later.</p>
  </header>
  <nav class="tabs pl-tabs" aria-label="Referral programs">
    <button :aria-current="refTab==='friend'?'page':null" @click="refTab='friend'">Refer a friend</button>
    <button :aria-current="refTab==='partner'?'page':null" @click="refTab='partner'">Affiliate partner</button>
  </nav>
          <div v-if="refTab==='partner'">
            <div class="card">
              <div class="lbl">Who it's for</div>
              <p class="sub" style="margin:6px 0 0">People who send real volume: an audience, a newsletter,
                a community, or a team that builds on treg for clients.</p>
              <div class="lbl" style="margin-top:16px">What you earn</div>
              <p class="sub" style="margin:6px 0 0">20% of every top-up your referrals make in their first
                6 months, paid in cash once you reach $100. Not credit, and no {{ref.cap.standard_limit ?? ref.cap.limit}}-referral cap.</p>
              <div class="lbl" style="margin-top:16px">How to get in</div>
              <p class="sub" style="margin:6px 0 14px">Apply with your channels and your audience. We review
                every application ourselves.</p>
              <a class="btn primary sm" href="https://partners.dub.co/treg/apply" target="_blank"
                 rel="noopener" @click="track('affiliate_apply_clicked')" style="text-decoration:none">Apply to be an affiliate partner</a>
              <p class="sub" style="margin:12px 0 0">Already a partner?
                <a href="https://partners.dub.co" target="_blank" rel="noopener"
                   @click="track('affiliate_login_clicked')">Log in to see your link and earnings</a>.</p>
            </div>
            <p class="sub" style="margin:12px 0 0">Just want to tell a friend? The
              <a href="#" @click.prevent="refTab='friend'">refer-a-friend</a> program pays
              {{money(ref.terms.referrer_micro)}} in credit per friend, no application needed.</p>
          </div>

          <template v-if="refTab==='friend'">

          <p v-if="ref.loading" class="sub">Loading…</p>
          <!-- ONE column for the whole view. The children carry no max-width of their own: three
               different ones is what made the card, the tiles and the table start and end at three
               different x-positions. -->
          <div v-else>
            <!-- Everyone with a team gets a link — including free-tier users, who on a product
                 pitched as "$1.00 free, no card" are most users and the likeliest to tell a friend.
                 This branch is now only the degenerate case (no team to pay the reward into), kept
                 because the reward has to land SOMEWHERE and a silent zero is the worst version. -->
            <div v-if="!ref.eligible" class="card" style="margin-top:14px">
              <div class="lbl">Create a team to unlock your link</div>
              <p class="sub" style="margin:6px 0 12px">Referral rewards are paid as credit into a
                team you own, so you'll need one first.</p>
              <button class="btn primary sm" @click="go('orgs')">Go to teams</button>
            </div>

            <template v-else>
              <div class="card" style="margin-top:14px">
                <label for="ref-link">Your link</label>
                <div class="field">
                  <input id="ref-link" readonly :value="ref.link" @focus="$event.target.select()"/>
                  <button class="btn primary" @click="copyRefLink">{{refCopied?'Copied':'Copy'}}</button>
                </div>
                <p class="sub" style="margin:10px 0 0" v-if="ref.credit_org">
                  Your reward lands in <b>{{ref.credit_org.name}}</b>.</p>
              </div>

              <div class="statgrid">
                <div class="stat"><div class="n">{{ref.totals.signed_up}}</div><div class="l">signed up</div></div>
                <div class="stat"><div class="n">{{ref.totals.topped_up}}</div><div class="l">topped up</div></div>
                <div class="stat"><div class="n">{{money(ref.totals.earned_micro)}}</div><div class="l">earned</div></div>
              </div>
              <p v-if="ref.totals.pending_micro" class="sub" style="margin:-8px 0 0">
                {{money(ref.totals.pending_micro)}} on the way — rewards land
                {{ref.terms.hold_days}} days after your friend adds funds.</p>

              <!-- The cap refusal IS the commercial conversation, same posture as a daily-cap
                   refusal: it names the limit and points at a human rather than silently paying 0. -->
              <div v-if="ref.cap.limit != null && ref.cap.paid >= ref.cap.limit" class="card"
                   style="margin-top:14px;border-color:var(--accent)">
                <div class="lbl">You've hit the {{ref.cap.limit}}-referral limit</div>
                <p class="sub" style="margin:6px 0 0">That's as far as the self-serve program goes.
                  If you're sending real volume, switch to the Affiliate partner tab above — we pay affiliate partners in cash.</p>
              </div>

              <h2>Your referrals</h2>
              <p v-if="!ref.referrals.length" class="sub" style="margin:0">
                Nobody yet. Share your link above.</p>
              <!-- House-style table: bare `<table>` is ALREADY a card (background, border, radius)
                   and `th,td` already carry 10px/13px padding. Overriding that padding to `8px 0`
                   is what pushed the amount flush against the card's own right edge. -->
              <table v-else>
                <tr><th>Who</th><th>Signed up</th><th>Status</th><th style="text-align:right">Reward</th></tr>
                <tr v-for="(r,i) in ref.referrals" :key="i">
                  <td>{{r.email || '—'}}</td>
                  <td class="sub" style="white-space:nowrap">{{bhistDate(r.signed_up_at)}}</td>
                  <td>{{refStatus(r)}}</td>
                  <td style="text-align:right;font-family:var(--mono);white-space:nowrap">
                    <span v-if="r.reward_micro">{{money(r.reward_micro)}}</span>
                    <span v-else class="muted">—</span>
                  </td>
                </tr>
              </table>
            </template>
          </div>
          </template>

</div>
</template>

<style scoped>
.referrals { max-width:780px; }
.referrals .card { padding:20px; }
.referrals label, .referrals h2 { font-weight:600; }
.referrals .field { margin-top:10px; }
.referrals .field input { font:13px var(--mono); text-overflow:ellipsis; }
.referrals .statgrid { grid-template-columns:repeat(3,minmax(0,1fr)); margin:16px 0 28px; }
.referrals .n { overflow-wrap:anywhere; }
.referrals .l { font-size:13px; }
.referrals h2 { margin:0 0 6px; }
@media(max-width:620px) {
  .referrals .statgrid { gap:8px; }
  .referrals .stat { padding:12px 10px; }
  .referrals .n { font-size:clamp(15px,4vw,22px); }
  .referrals .l { font-size:12px; }
}
</style>
