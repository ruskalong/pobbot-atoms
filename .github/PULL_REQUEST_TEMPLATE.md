## Summary

- **What atom or pack changed?**
  - Target path(s): `core/agents/...` or `packs/<pack>/...`
- **What real-world pain did this solve?**
  - Describe the concrete failure mode or workflow gap that motivated this methodology upgrade.
- **Orthogonal Counterpart Check**
  - Which disjoint verifier atom (`qa-*` / `review-*` / `data-*`) checks this atom's output?
  - Counterpart slug(s): ``

## Mandatory 3-Point Privacy & Client-Clean Attestation

- [ ] **Zero Personal Privacy**: Confirmed zero personal paths, real names, family details, phone numbers, personal emails, or private/CGNAT IPs.
- [ ] **Zero Client / Employer / Deal Leakage**: Confirmed zero client names, employer names, deal codenames, confidential metrics, or raw data files; verified against local `~/.pob-atoms/deny-terms.txt`.
- [ ] **Pure Methodology + Explicit Human Approval**: Confirmed this PR contains only abstract, reusable methodology (Abstraction Ladder Level 2) and the human owner explicitly reviewed and approved the exact sanitized diff prior to submission.

## Mechanical Verification

- [ ] `./bin/pob-atoms build-index --core . --json` run (if atoms/packs were added or edited)
- [ ] `./bin/pob-atoms check --core . --strict-oss --json` passed with `0` errors
- [ ] `python3 -m unittest discover -s tests -v` passed 100%
