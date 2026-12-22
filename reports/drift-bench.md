# Drift bench

Monte Carlo evidence for the drift alarm (a mixture e-SR e-detector fed by audit labels) and for the
certificate's mixing prior, at eps = 1% and alpha = 5%. The detector mixes alternative
error rates of 2, 3, 5, 10 times eps with equal weights.
Produced by `python -m undebit.evals.drift_bench --streams 2000 --seed 20261221` in 83 s.

A stream is one stratum's labels in decision order; each label is wrong with probability p,
independently. At the 10% audit rate one label stands for about 10 autonomous decisions.
Cells show the median and the 90th percentile (median / p90). `>N` means not within the N labels
simulated. Intervals are 95%: for medians from order statistics (no distribution assumed), for shares
exact binomial ones.

## 1. The error rate jumps: labels until autonomy stops

A certified stratum has n0 correct labels since its last reset; then its error rate jumps to p1
(2,000 streams per row, the same streams in every column; 8,000 labels after the jump).
- Today's rules stop autonomy when certified() turns false or should_revoke() fires, on the counts
  since the reset.
- The drift alarm (e-SR) stops it when its statistic reaches c. It starts when the stratum is certified,
  so at the jump it has seen n0 - 449 correct labels.
- Today + e-SR: whichever fires first (the proposal keeps today's rules).
- c = 2,000 is the proposed threshold; the others are shown for comparison.

| p1 | n0 | today's rules | e-SR c = 1,000 | e-SR c = 2,000 | e-SR c = 5,000 | today + e-SR c = 1,000 | today + e-SR c = 2,000 | today + e-SR c = 5,000 |
|---|---|---|---|---|---|---|---|---|
| 2% | 500 | 34 / 117 | 271 / 655 | 372 / 931 | 549 / 1,291 | 34 / 117 | 34 / 117 | 34 / 117 |
| 2% | 2,000 | 674 / 1,108 | 257 / 655 | 378 / 905 | 546 / 1,288 | 257 / 655 | 378 / 880 | 540 / 1,036 |
| 2% | 5,000 | 2,513 / 3,455 | 253 / 651 | 344 / 897 | 504 / 1,266 | 253 / 651 | 344 / 897 | 504 / 1,266 |
| 2% | 20,000 | >8,000 / >8,000 | 250 / 630 | 349 / 918 | 531 / 1,305 | 250 / 630 | 349 / 918 | 531 / 1,305 |
| 3% | 500 | 24 / 78 | 136 / 328 | 181 / 410 | 237 / 523 | 24 / 78 | 24 / 78 | 24 / 78 |
| 3% | 2,000 | 383 / 589 | 129 / 314 | 172 / 412 | 236 / 533 | 129 / 314 | 172 / 412 | 236 / 531 |
| 3% | 5,000 | 1,390 / 1,805 | 133 / 320 | 174 / 409 | 246 / 545 | 133 / 320 | 174 / 409 | 246 / 545 |
| 3% | 20,000 | 7,468 / >8,000 | 133 / 318 | 176 / 400 | 242 / 534 | 133 / 318 | 176 / 400 | 242 / 534 |
| 5% | 500 | 14 / 47 | 67 / 154 | 84 / 180 | 106 / 219 | 14 / 47 | 14 / 47 | 14 / 47 |
| 5% | 2,000 | 213 / 308 | 65 / 148 | 81 / 176 | 101 / 221 | 65 / 148 | 81 / 176 | 101 / 221 |
| 5% | 5,000 | 725 / 926 | 65 / 149 | 79 / 179 | 102 / 216 | 65 / 149 | 79 / 179 | 102 / 216 |
| 5% | 20,000 | 3,835 / 4,279 | 64 / 147 | 79 / 178 | 100 / 223 | 64 / 147 | 79 / 178 | 100 / 223 |

95% intervals for the medians above:

| p1 | n0 | today's rules | e-SR c = 1,000 | e-SR c = 2,000 | e-SR c = 5,000 | today + e-SR c = 1,000 | today + e-SR c = 2,000 | today + e-SR c = 5,000 |
|---|---|---|---|---|---|---|---|---|
| 2% | 500 | 32–37 | 260–282 | 357–389 | 525–569 | 32–37 | 32–37 | 32–37 |
| 2% | 2,000 | 662–689 | 248–271 | 357–392 | 523–572 | 248–271 | 357–392 | 520–562 |
| 2% | 5,000 | 2,487–2,559 | 240–266 | 331–359 | 489–528 | 240–266 | 331–359 | 489–528 |
| 2% | 20,000 | >8,000–>8,000 | 238–262 | 336–366 | 510–558 | 238–262 | 336–366 | 510–558 |
| 3% | 500 | 23–25 | 131–141 | 173–188 | 228–246 | 23–25 | 23–25 | 23–25 |
| 3% | 2,000 | 376–392 | 123–135 | 165–178 | 227–247 | 123–135 | 165–178 | 227–247 |
| 3% | 5,000 | 1,378–1,401 | 128–139 | 168–182 | 234–254 | 128–139 | 168–182 | 234–254 |
| 3% | 20,000 | 7,424–7,507 | 126–139 | 169–186 | 233–252 | 126–139 | 169–186 | 233–252 |
| 5% | 500 | 13–15 | 65–70 | 80–87 | 102–109 | 13–15 | 13–15 | 13–15 |
| 5% | 2,000 | 209–217 | 63–68 | 78–85 | 98–105 | 63–68 | 78–85 | 98–105 |
| 5% | 5,000 | 719–734 | 63–67 | 77–83 | 100–105 | 63–67 | 77–83 | 100–105 |
| 5% | 20,000 | 3,819–3,857 | 62–67 | 76–82 | 97–104 | 62–67 | 76–82 | 97–104 |

A young detector. At n0 = 500 the detector has seen only 51 correct labels since
certification, so it starts at 25.4 instead of the settled 45.06, and needs a few more labels.
On the same streams, the e-SR medians (/ p90) with the detector as started and with a settled one:

| p1 | c = 1,000, as started | c = 1,000, settled | c = 2,000, as started | c = 2,000, settled | c = 5,000, as started | c = 5,000, settled |
|---|---|---|---|---|---|---|
| 2% | 271 / 655 | 253 / 635 | 372 / 931 | 357 / 916 | 549 / 1,291 | 534 / 1,266 |
| 3% | 136 / 328 | 130 / 316 | 181 / 410 | 172 / 395 | 237 / 523 | 229 / 517 |
| 5% | 67 / 154 | 65 / 147 | 84 / 180 | 80 / 176 | 106 / 219 | 104 / 215 |

In decisions: at p1 = 3% after a 5,000-label history, today's rules stop autonomy after a median
of 1,390 labels, about 13,900 autonomous decisions of which about 417 are wrong; with the drift alarm at c = 2,000, after 174 labels, about 1,740 decisions of which about 52 are wrong.

## 2. No change: labels until the first false alarm

The error rate stays constant within the budget and the detector starts fresh, as it does at
certification (2,000 streams of 100,000 labels per rate, the same streams for every c). Cell: median labels to the first alarm [95% interval];
share of streams that alarmed within 100,000 labels.

| c | p = 0.3% | p = 0.5% | p = 0.7% | p = 1% |
|---|---|---|---|---|
| 1,000 | 45,439 [42,232–48,997]; 0.78 | 8,701 [8,063–9,239]; 1.00 | 3,091 [2,922–3,235]; 1.00 | 1,190 [1,120–1,253]; 1.00 |
| 2,000 | >100,000 [>100,000–>100,000]; 0.33 | 27,616 [26,134–29,187]; 0.92 | 7,890 [7,437–8,337]; 1.00 | 2,168 [2,046–2,312]; 1.00 |
| 5,000 | >100,000 [>100,000–>100,000]; 0.05 | >100,000 [>100,000–>100,000]; 0.37 | 30,578 [28,792–32,341]; 0.89 | 5,364 [4,970–5,697]; 1.00 |

## 3. Average run length at p = eps

While the error rate stays within the budget, the mean number of labels to a false alarm is at least c
(Shin, Ramdas and Rinaldo 2023, Theorem 2.4); p = eps is the worst case. 2,000 streams, cut at 100,000 labels
(a cut run counts as the horizon, so the mean is a lower bound).

| c | mean labels to the first alarm [95% interval] | median | runs cut at the horizon | mean >= c |
|---|---|---|---|---|
| 1,000 | 1,610 [1,546–1,674] | 1,196 | 0 | yes |
| 2,000 | 3,101 [2,977–3,225] | 2,245 | 0 | yes |
| 5,000 | 7,835 [7,488–8,181] | 5,321 | 0 | yes |

## 4. The certificate's mixing prior

Today's uniform prior on (0, eps) against Beta(1, 300) = Beta(1, 3/eps) truncated to (0, eps),
tuned to strata that run at about eps/3.

### Clean labels needed (decisions_needed)

Labels needed to certify with k wrong among them.

| prior | k = 0 | k = 1 | k = 2 | k = 3 | k = 4 | k = 5 |
|---|---|---|---|---|---|---|
| uniform | 449 | 683 | 882 | 1,065 | 1,238 | 1,404 |
| Beta(1, 100) | 417 | 657 | 862 | 1,049 | 1,226 | 1,396 |
| Beta(1, 200) | 392 | 640 | 850 | 1,042 | 1,224 | 1,397 |
| Beta(1, 300) (tuned) | 374 | 629 | 845 | 1,042 | 1,228 | 1,405 |
| Beta(1, 500) | 351 | 619 | 847 | 1,054 | 1,248 | 1,434 |

Sensitivity to b (clean labels needed, k = 0): b = 100: 417, b = 200: 392, b = 300: 374, b = 500: 351.

### Labels to the first certification under continuous monitoring

20,000 streams of 20,000 labels per rate, the same streams for both priors;
the certificate is re-checked after every label. At p = eps every certification is a false one, and
the guarantee keeps that share at or below alpha = 5%.

| true error rate | uniform: median [95% interval] | tuned: median [95% interval] | uniform: certified within 20,000 | tuned: certified within 20,000 |
|---|---|---|---|---|
| 0% | 449 [449–449] | 374 [374–374] | 1.000 [1.000–1.000] | 1.000 [1.000–1.000] |
| 0.1% | 449 [449–449] | 374 [374–374] | 1.000 [1.000–1.000] | 1.000 [1.000–1.000] |
| 0.2% | 683 [683–683] | 629 [629–629] | 1.000 [1.000–1.000] | 1.000 [1.000–1.000] |
| 0.3% | 882 [882–882] | 845 [629–845] | 1.000 [1.000–1.000] | 1.000 [1.000–1.000] |
| 0.5% | 1,875 [1,875–1,875] | 1,743 [1,743–1,906] | 1.000 [1.000–1.000] | 1.000 [1.000–1.000] |
| 0.7% | 6,032 [6,032–6,157] | 7,267 [7,139–7,394] | 0.965 [0.962–0.967] | 0.930 [0.927–0.934] |
| 1% (= eps: false certification) | >20,000 [>20,000–>20,000] | >20,000 [>20,000–>20,000] | 0.043 [0.040–0.045] | 0.048 [0.045–0.051] |

### Displayed bound

anytime_upper_bound at alpha = 5%: tighter for clean strata, looser for strata with errors.

| k | n | uniform | Beta(1, 300) |
|---|---|---|---|
| 0 | 374 | 0.01199 | 0.00999 |
| 0 | 449 | 0.00999 | 0.00850 |
| 0 | 1,000 | 0.00450 | 0.00412 |
| 1 | 1,000 | 0.00683 | 0.00641 |
| 3 | 1,000 | 0.01064 | 0.01042 |
| 5 | 200 | 0.06879 | 0.08574 |
| 0 | 5,000 | 0.00090 | 0.00088 |
| 10 | 5,000 | 0.00435 | 0.00437 |

## Checks

- Today's rules: the k-curves agree with certified() and should_revoke() at 2,118 sampled (k, n), n <= 28,000, on both sides of each edge.
- The certification curves of both priors agree with certified(k, n, eps, alpha, a, b) at 2,380 sampled (k, n).
- The vectorised detector equals certify.esr_update and esr_statistic on 14,400 random labels.
- All-correct labels settle the statistic at 45.0625 (98.00, 48.50, 23.75, 10.00); from there 2 wrong labels give 645.06 and 3 give 4,095.06.
