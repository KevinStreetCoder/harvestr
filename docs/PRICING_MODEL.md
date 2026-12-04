# Trove — Pricing Model

> Status: **DRAFT for owner review.** Companion to `docs/COMMERCIALIZATION_SPEC.md`
> (which locked: subscription model, crypto-only at launch via self-hosted BTCPay,
> free tier = 5 recording sessions / rolling 24h, each capped at 1h). This doc sets
> the **actual prices and structure**, grounded in what the service really costs to
> run and in what users of this category will pay. Figures are current to Dec 2026;
> verify live prices before launch.

---

## 1. The one fact that drives everything: our marginal cost per user is ~$0

Trove's architecture (spec §1, §10) puts **all the expensive work on the user's own
machine**. We never host, store, or transit any media, model list, or recording.
Our servers only ever handle **signed licensing + metering JSON** and **non-custodial
crypto invoices**. Concretely:

- `/session/start`, `/session/heartbeat`, `/license/activate`, `/license/status`
  are tiny signed JSON requests. A free user does at most 5 sessions/day, each
  heartbeating a small payload; a paid user a few more. **Bandwidth per user per
  month is kilobytes, not gigabytes.**
- The metering store is `account_id → {tier, counters, last_seen}` — a few hundred
  bytes per account. **10,000 users is a few MB of Postgres.**
- BTCPay is **non-custodial**: it settles crypto straight to the operator's wallet,
  so we take on **no custody, no processor percentage** (unlike the 10–15% adult
  card IPSPs the spec defers).

So the cost of serving one more user rounds to zero, and **the entire bill is
near-fixed infrastructure.** This is the opposite of a streaming/hosting business,
and it should shape the pricing: we are not recovering a per-user cost, we are
funding a small fixed service plus the ongoing engineering that keeps the tool
working. Price for **adoption and fairness**, not cost-plus.

### 1.1 What the fixed infrastructure actually costs (monthly)

| Component | What it is | Realistic cost |
|---|---|---|
| License/metering service | FastAPI + Postgres (small VPS; Postgres co-located at low volume) | **$6–12/mo** (e.g. Hetzner CX22 ≈ €4–5, DigitalOcean $6–12) |
| BTCPay Server (self-hosted, non-custodial) | pruned bitcoind + Lightning; ~2 vCPU / 2–4 GB / ~80 GB NVMe | **€10–30/mo** per BTCPay's own guidance |
| Domain + TLS | one domain, Let's Encrypt | **~$1–2/mo** amortized |
| Backups / monitoring | snapshots, uptime check | **~$2–5/mo** |
| **Baseline total** | can co-locate the license service on the BTCPay box early | **≈ $20–50/mo**, often closer to **$20** at the start |

Scaling: this stays flat into the thousands of users. The only component that grows
is Postgres, and it grows by megabytes. A second license-service VPS behind a load
balancer isn't needed until *very* large scale.

Sources: [BTCPay deployment guide](https://docs.btcpayserver.org/Deployment/),
[BTCPay merchant setup / hosting cost 2026](https://xtom.com/blog/how-to-setup-btcpay-crypto-payment-processing),
[Bitcoin full node on a VPS — pruned requirements 2026](https://valebyte.com/es/blog/bitcoin-full-node-on-a-vps-pruned-vs-full-2026-requirements/).

### 1.2 Crypto fee reality (this shapes the plan structure)

Non-custodial crypto has no processor %, but it has **network fees**, and they fall
on small, frequent charges hardest:

- **Lightning:** a few to tens of sats per payment once a channel exists — **a
  fraction of a cent.** Ideal for a recurring monthly charge.
- **On-chain BTC:** roughly a few hundred sats for a standard tx (≈ cents at calm
  times, but **spikes to dollars** during congestion). A $8 monthly charge paid
  on-chain can lose 10–30%+ to fees in a busy week — bad for everyone.

**Implication:** favor **yearly and lifetime** for on-chain settlement (fee is a
rounding error on a larger, infrequent payment), and steer **monthly** to
**Lightning** (and/or a low-fee stablecoin rail if added later). This is a pricing-
structure decision, not just an ops detail.

Sources: [Lightning vs on-chain fees 2026 (BloFin)](https://blofin.com/academy/education/lightning-vs-on-chain-bitcoin),
[Lightning fee savings calculator](https://www.spark.money/tools/bitcoin-lightning-fee-savings-calculator),
[Bitcoin transaction fees explained 2026](https://bitcoinwell.com/blog/bitcoin-transaction-fees-explained-2026).

---

## 2. What the market pays, and what this audience accepts

- **Direct competitor pricing** in this exact niche: **CaptureGem ≈ $11/mo** (with a
  limited free tier and a one-time ~$18 HD-premium mention); the open-source tools
  (CTBrec, StreaMonitor) are **free**. So the paid alternative anchors at **~$11/mo**,
  and "free but you maintain it yourself" is the other pole.
- **Willingness to pay** (FUTO self-selected survey, indicative): **>94% willing to
  pay** something for software they value, **~$18 average**. Privacy self-hosters
  **prefer one-time over subscription** and are hostile to *per-launch* call-home
  DRM — but accept a subscription when it funds **ongoing value** (updates,
  maintenance), and accept **anonymous/crypto** payment.
- **The honest recurring-value story** (spec §7's reality check: a paid flag is
  trivially patched, so paid value must include things that genuinely need ongoing
  work): the research shows these sites **break constantly** — Cloudflare, StripChat
  "mouflon" key rotation, Chaturbate edge/audio, domain churn. **Keeping the capture
  modules working is real, continuous engineering**, and that — plus signed
  auto-updates and the metering/licensing service — is what a subscription legitimately
  buys. That framing is both true and defensible.

---

## 3. Recommended pricing

One binary across the app (spec §2): same build for everyone, entitlement comes from
a signed token. Two states — **Free** and **Plus** — with three ways to buy Plus.

| Plan | Price | Billing | What it unlocks |
|---|---|---|---|
| **Free** | $0 | none (no card, no email) | 5 recording sessions / rolling 24h, each auto-capped at **1 hour**. Full multi-site tracking + archive within those caps. Metered server-side (spec §3, §5). |
| **Plus — Monthly** | **$8 / mo** | crypto, **Lightning preferred** | Everything below, billed monthly. |
| **Plus — Yearly** | **$60 / yr** (≈ $5/mo, ~37% off) | crypto (on-chain fine) | Same, best value; fewer renewals = fewer on-chain settlements. **Recommended default.** |
| **Plus — Lifetime** | **$120** one-time | crypto (on-chain fine) | Same, for the one-time-preference crowd; honestly scoped as **lifetime updates for the current major line** (see §3.3). |

**Plus removes the caps and unlocks the paid features:**
- No 1-hour session cap; unlimited sessions / tracked models / concurrency.
- **Feature A — private/paid-show capture** with the user's own cookies (the headline
  Phase 2 paid feature).
- The **session vault UI** + connected-accounts management (Feature B).
- **Signed auto-updates** and priority site-breakage fixes.
- **Notifications** (model live / capture started / session expired / disk low).

### 3.1 Why these numbers

- **$8/mo undercuts the $11 competitor** while staying clearly a paid product (not a
  race to the bottom that signals "abandonware"). It also sits just under the ~$18
  willingness-to-pay *per month would be too high*, so monthly is deliberately the
  least-pushed option.
- **$60/yr ≈ $5/mo** lands right at the sweet spot: below the competitor's annualized
  ~$132, comfortably within willingness-to-pay as a single yearly decision, and
  crypto-friendly (one settlement a year).
- **$120 lifetime** ≈ two years of yearly. Given marginal cost ≈ $0, lifetime is
  viable and directly answers the audience's one-time preference; pricing it at ~2×
  yearly keeps it from cannibalizing the recurring revenue that funds maintenance.

### 3.2 Why a subscription at all (and not only one-time)

Because the *cost* is ongoing: these sites break on their own schedule and the tool
stops working without continuous patches (research §2). A one-time-only model funds
the first release and then starves the maintenance the product depends on. Offering
**lifetime as one option** honors the preference without betting the whole model on
it. (If the owner wants to avoid subscriptions entirely, see §6 Q2.)

### 3.3 "Lifetime" done honestly

Lifetime = perpetual use of the version line you bought + updates within that major
line, **not** a blank cheque for all future major rewrites. This is standard,
honest, and protects against a future where a major platform shift (e.g. widespread
DRM) requires a ground-up rework. State it plainly at purchase.

---

## 4. Free tier — is 5×1h the right give-away?

The spec locked 5 sessions/24h × 1h. Assessment against the research:

- It's **generous enough to prove value** (a user can actually capture real shows and
  see the Library/archive work) but **capped enough to convert** heavy users (the 1h
  cap bites exactly the people who'd pay).
- Because our marginal cost is ~$0, the free tier costs us **almost nothing** to run —
  it's a marketing/funnel expense, not a loss leader we need to limit for cost
  reasons. The only reason to keep it bounded is **conversion**, not spend.
- **Enforcement is already right** (spec §3, §5, Phase 1): 1h cap enforced locally +
  server-heartbeat backstop; session *count* metered server-side (client counters are
  resettable). Phase 1's `EntitlementManager` + `license_service` already implement
  this.

Recommendation: **keep 5×1h for launch.** It's defensible and cheap. Revisit only if
data shows it's too generous (low conversion) or too stingy (no activation).

---

## 5. Unit economics / break-even

With fixed infra ≈ **$20–50/mo** and marginal cost ≈ **$0**:

| Scenario | Payers needed to cover infra |
|---|---|
| $20/mo infra, Yearly $60 ($5/mo effective) | **4 yearly subscribers** |
| $50/mo infra, Yearly $60 | **10 yearly subscribers** |
| $50/mo infra, Monthly $8 | **~7 monthly subscribers** |
| $50/mo infra, Lifetime $120 (amortized over 24 mo) | **~10 lifetime buyers** |

**Break-even is a rounding error.** A dozen paying users funds the entire service;
everything beyond that is margin that funds maintenance and development. This is why
the pricing can afford to be fair and the free tier generous — we are not chasing
per-user cost recovery, we are funding a small fixed service and ongoing engineering.

---

## 6. Open questions for the owner

1. **Prices.** OK with **$8/mo · $60/yr · $120 lifetime**, or do you want a different
   anchor (e.g. match CaptureGem at $11/mo, or go leaner at $5/mo)?
2. **Lifetime yes/no.** Include the one-time lifetime option (strong appeal to this
   audience, slight recurring-revenue trade-off), or subscription-only to keep
   maintenance funded? If the owner prefers *one-time-primary*, we can flip lifetime
   to the headline and make yearly the "cheaper entry" — say the word.
3. **Crypto rails at launch.** Lightning + on-chain BTC via BTCPay is the plan. Add a
   **low-fee stablecoin / Monero** rail for monthly (better fees + stronger anonymity
   for monthly payers), or keep it BTC-only to start?
4. **Monthly via Lightning only?** Given fees, should monthly be **Lightning-only**
   (on-chain reserved for yearly/lifetime), or allow on-chain monthly with a visible
   "yearly is cheaper after fees" nudge?
5. **Free tier.** Keep 5×1h, or adjust now (it costs us ~nothing, so this is purely a
   conversion lever)?
6. **Intro / launch promo.** A time-limited launch price (e.g. first-year yearly at
   $45, or an early-adopter lifetime at $89) to seed the first cohort? (No content
   sharing / referral-of-recordings — spec §1.3 — but a simple discount code is fine.)

---

## 7. Sources

[BTCPay deployment](https://docs.btcpayserver.org/Deployment/),
[BTCPay hosting cost 2026 (xTom)](https://xtom.com/blog/how-to-setup-btcpay-crypto-payment-processing),
[pruned full node VPS requirements 2026](https://valebyte.com/es/blog/bitcoin-full-node-on-a-vps-pruned-vs-full-2026-requirements/),
[Lightning vs on-chain fees 2026 (BloFin)](https://blofin.com/academy/education/lightning-vs-on-chain-bitcoin),
[Lightning fee calculator](https://www.spark.money/tools/bitcoin-lightning-fee-savings-calculator),
[Bitcoin fees explained 2026](https://bitcoinwell.com/blog/bitcoin-transaction-fees-explained-2026).
Competitor pricing (CaptureGem) and willingness-to-pay (FUTO) are cited in
`docs/PHASE2_FEATURES.md` §2 and §9.

> Payment-processor, AML, and tax treatment of crypto software-license sales vary by
> jurisdiction — confirm with counsel before launch (spec §1.4). Nothing here is
> legal or financial advice.
