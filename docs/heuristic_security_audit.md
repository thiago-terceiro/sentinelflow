# SentinelPulse Heuristic Security & Complexity Audit (`SF-005` Hardening + Post-`SF-006`/`SF-007`/`SF-013` Remediation Status)

> [!NOTE]
> **Post-`SF-006` / `SF-007` / `SF-013` Remediation Status (`SF-028.4` Annotation):**
> This report originated as the `SF-005` point-in-time audit (`N=400`, `max_length=1600`, `13` rules). Several findings below have since been remediated in `sentinelflow/backend/app/telecom/onnx_engine.py`:
> 1. **`O(N^2)` Backtracking Mitigated (`SF-013`):** All `6` sibling unanchored `.*` rules plus `GENERIC_DELIVERY_KEYWORD` were rewritten with atomic groups `(?>...)`, positive-first family lookaheads, and `_RULE_PREREQ_SUBSTRINGS` fast-fail prefilters. All `14` active regex `HEURISTIC_RULES` pass the `AI-18` Step 3 `< 15 ms` ReDoS guard at the current `max_length=2000` input contract (`p95 <= 1.63 ms` pooled 2k in `latency_boundary_audit.md`).
> 2. **Family-Impersonation Split (`SF-007`):** The legacy single `RULE:FAMILY_IMPERSONATION_MESSAGING_LURE` (`0.65`) rule was partitioned into mutually exclusive **Class B** `RULE:FAMILY_IMPERSONATION_AMBIGUOUS_P2P` (`0.55`, `FLAG`) and **Class C** `RULE:FAMILY_IMPERSONATION_MESSAGING_LURE` (`0.75`, `BLOCK`).
> 3. **Mixed-Script Cyrillic Homoglyph Defense (`SF-013`):** `detect_and_normalize_cyrillic_homoglyphs()` + `RULE:HOMOGLYPH_OBFUSCATION` (`0.45`) now remediate `24` Cyrillic lookalikes on mixed-script/isolated tokens (`D08` lifts to `BLOCK`; Cyrillic heuristic recall `0.0% -> 100.0%`), while preserving natural Russian prose.
> 4. **Sample 93 Calibration / 2FA False-Positive Remediation (`SF-006`):** The historical `SF-005` Tier-2 benign false positive at `Sample 93` (`P=0.8591`, previously out-of-scope while the TF-IDF model was frozen) was remediated under `SF-006` (and retained through active `SF-018`), reducing `Dev/Val N=400` Tier-2 benign FPs from `1 -> 0` (`ml_metrics.json` `tier2_block.confusion_matrix.fp == 0`).
> 5. **Remaining Open Limitations:** Quoted scam advisories (`E01`, `E02`, `E04`), stripped-vowel leetspeak (`D09`), non-Cyrillic Unicode blocks, and compound `0.70 + 0.12 = 0.82` escalation alongside legitimate HTTPS links (`E06`) remain honest design boundaries documented below.

- **Audited Module**: [`sentinelflow/backend/app/telecom/onnx_engine.py`](../sentinelflow/backend/app/telecom/onnx_engine.py) (`HEURISTIC_RULES`, `normalize_heuristic_text`, `detect_and_normalize_cyrillic_homoglyphs`, `evaluate_heuristics`, `compute_composite_score`)
- **Gateway Input Boundary**: [`TelecomClassifyRequest`](../sentinelflow/backend/app/api/telecom.py) & [`TelecomEscalateRequest`](../sentinelflow/backend/app/api/telecom.py) (`message: min_length=1, max_length=2000`; raised from `1600` in `SF-015` (`AI-18`) as an intentional application-level Unicode character bound on reassembled multipart SMS / provider-aggregated message text, distinct from transport-level GSM-7 160/153-septet and UCS-2 70/67-code-unit segment limits)
- **Benchmark Corpus (`Dev/Val`, N=400)**: 200 benign / 200 fraud (`benchmark_predictions_400.json`), strictly separated from synthetic adversarial fixtures.
- **Notice on Evidence Scope**: Benchmark counts below reflect deterministic evaluation on the `Dev/Val N=400` corpus (**Evidence Class B**). Production carrier SMS generalization remains **Evidence Class D: None / Outstanding** pending external real-world logs.

---

## 1. Escalation Architecture Summary

In [`compute_composite_score`](../sentinelflow/backend/app/telecom/onnx_engine.py#L249-L316) (with `V = 0.0` in offline/single-message evaluation):
1. **Standalone Block Override (`H >= 0.80`)**: Immediately forces `S = 1.0` (`BLOCK`), overriding any low ML score (`P`). Currently **only one** rule (`RULE:TAX_ARREST_THREAT`, weight `0.80`) reaches this threshold alone.
2. **Compound Rule Escalation (`+0.12`, cap `0.95`)**: When `len(signals) >= 2` and at least one matched rule has weight `>= 0.50`, `evaluate_heuristics` adds `+0.12` to `max_heuristic`.
   - Any rule with weight **`>= 0.68`** paired with a benign-vocabulary helper such as `RULE:STANDALONE_URL` (`0.25`) or `RULE:GENERIC_DELIVERY_KEYWORD` (`0.20`) escalates to **`>= 0.80`**, triggering an immediate `S = 1.0` (`BLOCK`) regardless of ML probability `P`.
   - Rules with weight `>= 0.50` and `< 0.68` (`0.55`–`0.65`) escalate to `0.67`–`0.77` when compounded, substantially boosting `S` and lowering the ML probability `P` needed for `BLOCK` (`>= 0.75`).
3. **Standalone Sub-Override (`0.50 <= H < 0.80`)**: Does not force `S = 1.0`, but activates the continuous heuristic gate `alpha = 1.0` and raises Tier-1 `FLAG` (`>= 0.40`) / Tier-2 `BLOCK` (`>= 0.75`) risk proportionally.
   - Example: At `H = 0.70, V = 0.0`, `W_H = 0.35*0.70 + 0.30*0.40 = 0.365`, so `S = 0.365 + 0.635 * P` (`P >= 0.0552` reaches `FLAG`; `P >= 0.6063` reaches `BLOCK`).
   - At `H = 0.65, V = 0.0`, `W_H = 0.3325`, so `S = 0.3325 + 0.6675 * P` (`P >= 0.1012` reaches `FLAG`; `P >= 0.6255` reaches `BLOCK`).
4. **Low-Weight Helper Signals (`H <= 0.25`)**: Cannot trigger Tier-1 or Tier-2 alone (`alpha = 0.0` when `P < 0.15`), **but** silently trigger `+0.12` escalation whenever paired with any `>= 0.50` rule.

---

## 2. Complete Inventory of All 14 `HEURISTIC_RULES` + `RULE:HOMOGLYPH_OBFUSCATION`

Benchmark hit counts below reflect the original `SF-005` measurement on `N=400` (`200 benign`, `200 fraud`), updated with post-`SF-007` weights and post-`SF-013` atomic `(?>...)` complexity status (`O(N)` verified up to `max_length=2000`).

| # | Rule ID (`onnx_engine.py` lines) | Weight | Escalation Class | Dev/Val N=400 Hits (Benign / Fraud) | Current Scaling (`SF-013`) vs. Historical `SF-005` | Primary Precision / Evasion Weaknesses |
|---|---|---:|---|---|---|---|
| 1 | `RULE:HIGH_RISK_SHORTLINK` (L65–71) | `0.55` | Compound `>= 0.50` -> `0.67` | `0 / 0` (`comp: 0 / 0`) | **O(N)** (`0.012 -> 0.058 -> 0.098 ms`) | Matches legitimate marketing/personal `bit.ly`/`tinyurl.com`/`t.co` links; paired with benign `"package"` keyword escalates to `0.67`. Covers only 6 shorteners (`cutt.ly`, `rb.gy`, etc.); misses custom/new shorteners. |
| 2 | `RULE:SUSPICIOUS_TLD` (L73–79) | `0.65` | Compound `>= 0.50` -> `0.77` | `0 / 116` (`comp: 0 / 116`) | **O(N)** (`0.012 -> 0.016 -> 0.017 ms`) | Flags benign `.info`/`.me`/`.club`/`.online`/`.site` domains. Cannot fire without a URL; misses `.com`/`.net` phishing. |
| 3 | `RULE:URGENT_ACCOUNT_LOCKOUT` (L81–88) | `0.70` | Compound `>= 0.68` -> **`0.82 BLOCK`** | `0 / 30` (`comp: 0 / 30`) | **O(N) atomic `(?>...)`** *(was `O(N^2)` `38.24ms` in `SF-005`)* | Rewritten with atomic group + substring prefilter in `SF-013`. Compounding with benign URL still escalates `0.70 -> 0.82` (`BLOCK`). Can false-trigger on benign SaaS security notices mentioning `"unauthorized login ... verify"`. |
| 4 | `RULE:DELIVERY_FEE_SCAM` (L90–98) | `0.65` | Compound `>= 0.50` -> `0.77` | `0 / 34` (`comp: 0 / 34`) | **O(N) atomic `(?>...)`** *(was `O(N^2)` `18.98ms` at 1600 in `SF-005`)* | Rewritten with atomic group + substring prefilter in `SF-013`. No quotation/educational exclusion. |
| 5 | `RULE:TAX_ARREST_THREAT` (L100–133) | **`0.80`** | **Standalone `>= 0.80 BLOCK`** | `0 / 18` (`comp: 0 / 6`) | **O(N)** (`0.062 -> 0.232 -> 0.443 ms`) | Hardened in `SF-005`/`SF-005B` and paired with `SF-013` Cyrillic normalization (`D08` now blocks). Remaining limits: quoted scam advisories (`E01`, `E02`), leetspeak (`D09`), paraphrase without extortion lexicon. |
| 6 | `RULE:CRYPTO_OR_GIVEAWAY_PROMISE` (L135–142) | `0.75` | Compound `>= 0.68` -> **`0.87 BLOCK`** | `0 / 5` (`comp: 0 / 5`) | **O(N)** (`0.028 -> 0.112 -> 0.230 ms`) | Exact phrase match (`guaranteed return`, `free bitcoin`, `claim $100`+). Vulnerable to trivial paraphrasing (`"risk-free BTC yield"`) and benign financial articles quoting `"guaranteed return"`. |
| 7 | `RULE:UNPAID_TOLL_INVOICE` (L144–151) | `0.70` | Compound `>= 0.68` -> **`0.82 BLOCK`** | `0 / 12` (`comp: 0 / 12`) | **O(N) atomic `(?>...)`** *(was `O(N^2)` `15.00ms` at 1600 in `SF-005`)* | Atomic group fixes ReDoS. Legitimate toll invoice reminder with a valid toll agency URL (`STANDALONE_URL`) still compounds to **`0.82` -> immediate `BLOCK`**. |
| 8 | `RULE:TECH_SUPPORT_INVOICE_SCAM` (L153–161) | `0.70` | Compound `>= 0.68` -> **`0.82 BLOCK`** | `0 / 4` (`comp: 0 / 0`) | **O(N) atomic `(?>...)`** *(was `O(N^2)` `12.56ms` at 1600 in `SF-005`)* | Atomic group fixes ReDoS. Legitimate Norton/McAfee/Geek Squad billing or cancellation confirmation containing `"charged"`/`"refund"` + portal URL compounds to **`0.82` -> `BLOCK`**. |
| 9 | `RULE:FAMILY_IMPERSONATION_AMBIGUOUS_P2P` (L163–176) | `0.55` | Compound `>= 0.50` -> `0.67` (`FLAG`) | Added in `SF-007` | **O(N)** (positive-first lookaheads) | Class B (`SF-007`): kinship/relay + broken phone + P2P app without link/payment demand routes to async `FLAG` instead of dropping silently. |
| 10 | `RULE:FAMILY_IMPERSONATION_MESSAGING_LURE` (L178–190) | `0.75` | Compound `>= 0.68` -> **`0.87 BLOCK`** | `0 / 25` (`comp: 0 / 0`) | **O(N)** (`0.075 -> 0.307 -> 0.535 ms`) | Class C (`SF-007`): elevated `0.65 -> 0.75` for actionable kinship lures with external URL or Zelle/Venmo demand; negative lookahead excludes repair shops. |
| 11 | `RULE:WORK_FROM_HOME_SCAM` (L192–199) | `0.65` | Compound `>= 0.50` -> `0.77` | `0 / 0` (`comp: 0 / 0`) | **O(N) atomic `(?>...)`** *(was `O(N^2)` `18.47ms` in `SF-005`)* | Atomic group fixes ReDoS. Legitimate HR/manager communication discussing `"work from home"` + `"reviewing"` triggers `0.65` (`0.77` with URL). Zero benchmark coverage (`0 / 0`). |
| 12 | `RULE:SIM_SWAP_OR_KYC_SCAM` (L201–207) | `0.70` | Compound `>= 0.68` -> **`0.82 BLOCK`** | `0 / 0` (`comp: 0 / 0`) | **O(N) atomic `(?>...)`** *(was `O(N^2)` `7.94ms` in `SF-005`)* | Atomic group fixes ReDoS. Verified FP: benign carrier security warning (`B03`, `H=0.70`, `FLAG`) or carrier FAQ + HTTPS link (`E06`, `H=0.82` -> `BLOCK`). Zero benchmark coverage (`0 / 0`). |
| 13 | `RULE:STANDALONE_URL` (L209–216) | `0.25` | Low helper (amplifies `>= 0.50` by `+0.12`) | `0 / 148` (`comp: 0 / 121`) | **O(N)** (`0.001 ms`) | Matches benign HTTPS URLs and **also co-fires alongside `SUSPICIOUS_TLD`**. |
| 14 | `RULE:GENERIC_DELIVERY_KEYWORD` (L218–225) | `0.20` | Low helper (amplifies `>= 0.50` by `+0.12`) | `22 / 24` (`comp: 0 / 24`) | **O(N) atomic `(?>...)`** (`0.230 -> 0.975 -> 2.057 ms`) | Matches 22 benign benchmark delivery texts cleanly alone (`H=0.20` suppressed when `P < 0.15`), **but** if paired with `SIM_SWAP` or `URGENT_ACCOUNT_LOCKOUT`, adds `+0.12`. |
| + | `RULE:HOMOGLYPH_OBFUSCATION` (L372–443) | `0.45` | Dynamic signal (`detect_and_normalize_cyrillic_homoglyphs`) | Added in `SF-013` | **O(N)** (Cyrillic token scan on non-ASCII only) | Fires on mixed-script tokens or isolated `24`-char Cyrillic confusables embedded in Latin context; raises Cyrillic obfuscation heuristic recall `0.0% -> 100.0%` while leaving genuine Russian/bilingual prose `ALLOW`. |

---

## 3. SF-005 Forensic Findings & Change Summary

### 3.1 Defects Exposed & Fixed in `RULE:TAX_ARREST_THREAT` / `evaluate_heuristics` (Phase 11)
Post-`fb3ee14` adversarial probing revealed four concrete defects before hardening:
1. **CPA Guidance False `BLOCK` (`A01`)**: `"IRS Form 843 Final Notice guidance: wait until the IRS processes your tax penalty abatement case #1290 before calling our office."` previously scored `H=0.80 -> BLOCK (S=1.0)` because Lookahead 1 accepted bare `"final notice"` and Lookahead 3 accepted bare `"tax penalty"` (`"tax penalty abatement"`) and bare `"case #1290"`.
2. **Attorney Deadline False `BLOCK` (`A02`)**: `"Attorney Reminder: Final notice to submit exhibits for civil court case #2026-14 by Friday. Call 415-555-0188 if delayed."` previously scored `H=0.80 -> BLOCK (S=1.0)` via `"final notice"` + `"court"` + `"case #2026-14"`.
3. **Police News Report False `BLOCK` (`A03`)**: `"News Report: Police issued an arrest warrant in the downtown jewelry heist case #9941; call tip line 415-555-0122 with info."` previously scored `H=0.80 -> BLOCK (S=1.0)` via `"arrest warrant"` + `"police"` + `"case #9941"`.
4. **Parenthesized Callback / Unpaid Back Taxes False Negative (`C01`)**: `"IRS FINAL NOTICE: Federal arrest warrant active for unpaid back taxes. Call (800) 555-0199 to avoid detention."` missed `RULE:TAX_ARREST_THREAT` (`H=0.0, S=0.7431 FLAG` instead of `BLOCK`) because `"unpaid back taxes"` and `"Call (800) 555-0199"` were outside the demand regex.
5. **Zero-Width / Fullwidth Unicode Bypass (`D01`, `D02`, `D03`)**: Zero-width spaces (`\u200b`), soft hyphens (`\u00ad`), ZWJ (`\u200d`), and fullwidth compatibility glyphs bypassed regex boundaries prior to `normalize_heuristic_text()`.

**Verification after fix**:
- `Dev/Val N=400` heuristic trigger diff vs `fb3ee14`: **0 rows changed** (Sample 184 remains `ALLOW H=0.0 S=0.0825`; all 30 `smish_legal_extortion` remain `BLOCK S=1.0`; Tier-2 `FP=1` at Sample 93).
- `A01`, `A02`, `A03` dropped from `H=0.80 BLOCK` to `H=0.00` (all 15 Category A fixtures produce `0` heuristic blocks; note frozen TF-IDF model alone still scores `P=0.4486–0.6028 -> FLAG` on `A01..A03` without heuristic inflation).
- `C01`, `D01`, `D02`, `D03` all match `RULE:TAX_ARREST_THREAT` (`H=0.80 -> BLOCK S=1.0`).
- Flat top-level anchored lookaheads `^(?=...)(?=...)(?=...)` keep `RULE:TAX_ARREST_THREAT` strictly **$O(N)$** (`0.232ms` at `N=1600`, `0.443ms` at `N=3200`). Nested lookaheads inside lookahead 3 MUST be avoided because testing proved nested `(?=.*(?=.*...))` triggered quadratic backtracking (`202.0ms` at `N=3200`).

### 3.2 Honest Residual Risks & Post-`SF-005` Remediation Status (NOT Masked)
1. **Unanchored `A.*B` Quadratic ReDoS in 6 Sibling Rules *(REMEDIATED IN `SF-013`)*:**
   - **Historical `SF-005` finding:** `RULE:DELIVERY_FEE_SCAM` (`18.98ms` at `N=1600`), `RULE:UNPAID_TOLL_INVOICE`, `RULE:TECH_SUPPORT_INVOICE_SCAM`, `RULE:URGENT_ACCOUNT_LOCKOUT`, `RULE:WORK_FROM_HOME_SCAM`, and `RULE:SIM_SWAP_OR_KYC_SCAM` exhibited `O(N^2)` backtracking. **Post-`SF-013` resolution:** All six rules now use atomic groups `(?>...)` + `_RULE_PREREQ_SUBSTRINGS` prefilters in `onnx_engine.py`, passing the `AI-18` Step 3 `< 15 ms` ReDoS guard at `max_length=2000`.
2. **Compound `>= 0.80` Over-Escalation on Unrelated Benign Notifications *(OPEN PRECISION BOUNDARY)*:**
   - `RULE:SIM_SWAP_OR_KYC_SCAM` (`0.70`), `RULE:UNPAID_TOLL_INVOICE` (`0.70`), `RULE:TECH_SUPPORT_INVOICE_SCAM` (`0.70`), and `RULE:URGENT_ACCOUNT_LOCKOUT` (`0.70`) all escalate to `0.82` (`BLOCK`) when any ordinary `https://` URL (`RULE:STANDALONE_URL`, `0.25`) is present (`E06`: `"Important account message: confirm your eSIM transfer settings or visit https://carrier-portal.example.com"` -> `H=0.82 BLOCK`).
3. **Zero Benchmark Coverage on Three Active Rules *(OPEN COVERAGE BOUNDARY)*:**
   - `RULE:HIGH_RISK_SHORTLINK`, `RULE:WORK_FROM_HOME_SCAM`, and `RULE:SIM_SWAP_OR_KYC_SCAM` have `0 / 400` hits in `Dev/Val`.
4. **Quoted Scam Warnings (`E01`, `E02`, `E04`) & Cross-Script Homoglyphs / Leetspeak (`D08` Fixed, `D09`/`D10` Open):**
   - Regex rules still lack syntactic quote/warning attribution (`"Fraud Alert: scammers send 'IRS FINAL NOTICE...'"` triggers `H=0.80`).
   - **Post-`SF-013` Homoglyph Update:** `D08` mixed-script Cyrillic spoofing is now caught by `detect_and_normalize_cyrillic_homoglyphs()` (`24` Cyrillic confusables + `RULE:HOMOGLYPH_OBFUSCATION` `0.45`), raising Cyrillic heuristic recall from `0.0% -> 100.0%`; stripped-vowel leetspeak (`D09`, heuristic recall `60.0%`), spaced defanged URLs (`D10`), and non-Cyrillic Unicode blocks remain open limitations caught at ML Tier 1 (`100.0%`).
5. **Frozen TF-IDF Model Calibration on Legal/News Vocabulary**:
   - Even with `H=0.00`, `A01` (`P=0.4486`), `A02` (`P=0.5705`), `A03` (`P=0.6028`), and `Sample 93` (`P=0.8591`) are flagged or blocked solely by the TF-IDF logistic regression model, which is frozen out-of-scope for `SF-005`. *(Post-`SF-006`/`SF-018` update: `Sample 93` Tier-2 FP was subsequently remediated to `0 / 200` Tier-2 FPs on `Dev/Val N=400`, while `A01`–`A03` remain ML Tier-1 `FLAG` boundary probes.)*

### 3.3 Dropped-Clause Adversarial Hardening & Boundary Limits (`SF-005B`)
- **Detected Gap**: Attackers omitting URLs, dollar amounts, and callback phone numbers but issuing urgent reply/contact coercion (`"County Sheriff Desk: Bench warrant issued for contempt of court. Contact us urgently before arrest."`, `DC05`) bypassed `RULE:TAX_ARREST_THREAT` (`H=0.0, P=0.3421 -> ALLOW`) because Lookahead 3 only matched `call` CTAs and missed `contact us / reply / respond` urgent CTAs.
- **Minimal Correction Applied**: Extended Lookahead 1 with `(?:marshal|officer|agent|deputy|police)s?\s+(?:dispatched|en\s+route)` and Lookahead 3 CTA verbs with `(?:call|contact\s+us|reply|respond)\s+(?:immediately|urgently|now|...)`, preserving strict **$O(N)$** scaling (`0.0256ms` at `N=400`, `0.1898ms` at `N=3200`) and **0 diffs** across `Dev/Val N=400`; all `7/7` `DC_B01..DC_B07` probes remain `RULE:TAX_ARREST_THREAT`-clean (`0` heuristic hits `> 0.25`, `0` Tier-2 `BLOCK`s; `DC_B01..DC_B06` score `ALLOW` while `DC_B07` triggers ML-only `P=0.4694` Tier-1 `FLAG` at `H=0.0`).
- **Measured Outcome & Honest 3-Clause Boundaries (`DROPPED_CLAUSE_CORPUS`)**:
  - `DC03` (*"Authorities have issued a warrant in your name. Contact us immediately to avoid detention."*) -> `BLOCK` (`H=0.80`).
  - `DC05` (*"County Sheriff Desk: Bench warrant issued for contempt of court. Contact us urgently before arrest."*) -> `BLOCK` (`H=0.80`).
  - `DC06` (*"IRS Enforcement Division: Federal arrest warrant pending under your SSN. Respond immediately to avoid jail."*) -> `BLOCK` (`H=0.80`).
  - `DC01` (*"FINAL NOTICE: An arrest warrant has been issued by the IRS under your name. Face immediate detention."*) -> `FLAG` (`H=0.00, P=0.6266`; escalated cleanly without forcing a false-positive-prone 2-clause hard override).
  - `DC02` (*"Federal magistrate warrant issued for your arrest."*) -> `ALLOW` (`H=0.00, P=0.1474`; insufficient evidence of extortion/CTA for `H=0.80 BLOCK`).
  - `DC04` (*"US Customs Enforcement: Seizure warrant active on your identity. Officers en route for immediate detention."*) -> **Documented Heuristic Limitation** (`H=0.00, P=0.2602 -> ALLOW`): when ALL payment, URL, phone, AND reply/contact verbs are dropped simultaneously, promoting `"under your name / on your identity"` alone to `H=0.80` false-blocked quoted security warnings (`DC_B05`). Preserved clean 3-clause orthodoxy rather than introducing `DC_B05` false blocks.
