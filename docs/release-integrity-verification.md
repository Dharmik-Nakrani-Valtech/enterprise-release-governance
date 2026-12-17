# Release Integrity Verification

> **Production Release = Approved Feature Versions − Rejected Features − Foreign Test Artifacts**

This document covers the design, the pseudo logic and the implementation of the check that proves the equation
above for every Stage (RS[0-9]*) and Production (RP[0-9]*) release. The check runs centrally in GitHub Actions and
needs no developer hooks.

| Part | File |
|---|---|
| Proof engine (classification and per-commit certificate) | [scripts/verify_release_contents.py](../scripts/verify_release_contents.py) |
| Independent re-check of the certificate | [scripts/verify_release_certificate.py](../scripts/verify_release_certificate.py) |
| Caller (manifest + UAT registry → approved/rejected SHAs) | [scripts/validate_release.py](../scripts/validate_release.py) |
| CI step | [.github/workflows/production-gate.yml](../.github/workflows/production-gate.yml): *Release integrity certificate* |
| Tests (acceptance A15) | [tests/test_release_integrity.py](../tests/test_release_integrity.py) |

---

## 1. Design

### 1.1 What is compared

The check compares **commits, not branch names or messages**. A release branch is a git commit graph, so
"what is in the release" has one exact answer:

    R = rev-list(release) − rev-list(base)        every commit the release adds to main

Each term of the equation is also turned into an exact commit set:

| Term | Set | Source of truth |
|---|---|---|
| Approved Feature Versions | **A** = ⋃ rev-list(approved SHA of f) − B | UAT registry: latest `PASSED` decision per feature, pinned SHA |
| Rejected Features | **F** = rev-list(rejected tips) − B − approved SHAs, + *contamination* | registry `FAILED` / `REVOKED` / `PENDING`, manifest `rejected_features`, branch tips |
| Foreign Test Artifacts | **T** = merges on the first-parent chain of each shared branch (test, stage, RS[0-9]*) + direct commits on those branches that belong to no known feature | the shared branches themselves |
| Allowed | **Allowed** = A − F − T | computed |

*Contamination* means commits on a rejected feature's own first-parent chain that appear inside an approved
feature without being on that feature's first-parent chain. This is what a `test → feature/*` merge leaves
behind.

### 1.2 The two structural terms

A real release contains two kinds of commit that are in none of the feature sets, and carry no product
code of their own:

- **M, assembly merges:** the merge commits that build RS/RP from main and the approved SHAs. A merge
  is accepted only when every parent is in Allowed ∪ M ∪ G ∪ B. Under `strict_merges` (the default) it
  must also add no content beyond its parents, so a hand-edited conflict resolution is rejected.
- **G, governance commits:** non-merge commits that change only the three governance data files
  (manifest, UAT registry, approvers). Any other path, even under `release-data/`, counts as code.

So the equation, as it is enforced, is:

    R  ==  (A − F − T)  ∪  M  ∪  G

### 1.3 Invariants (all must hold, otherwise the release is BLOCKED)

| # | Invariant | Error code |
|---|---|---|
| 1 | every approved SHA is an ancestor of the release | `MISSING_APPROVED_FEATURE` |
| 2 | R ∩ F = ∅ | `REJECTED_CONTENT_INCLUDED` |
| 3 | R ∩ T = ∅ | `TEST_ARTIFACTS_INCLUDED` |
| 4 | A_f ∩ (F ∪ T) = ∅ for every approved feature | `CONTAMINATED_APPROVAL`, `TEST_MERGE_IN_APPROVED` |
| 5 | R − Allowed − M − G = ∅ | `UNATTRIBUTED_COMMITS` |
| 6 | no release commit has the patch-id of a commit in F or of a test-only direct commit | `CHERRY_PICKED_FORBIDDEN_CHANGE` |
| 7 | no approved feature contains a shared-branch merge or squash, recognised by its message (this still works after test was reset) | `TEST_MERGE_IN_APPROVED` |
| 8 | production only: every approved SHA was deployed to Stage (merged into RS[0-9]* or stage) | `UNTESTED_APPROVAL` |
| 9 | no assembly merge adds content beyond its parents | `MANUAL_MERGE_RESOLUTION` |
| 10 | no release commit is a copy (rebase or cherry-pick, same patch-id) of a commit that a merge into a shared branch attributes to a branch not approved for this release | `FOREIGN_CHANGE_COPIED` |

If 1 to 10 hold, then R == Allowed ∪ M ∪ G, which means **Production = Approved − Rejected − Foreign Test
Artifacts**. The engine checks this equality directly as well: `proof.holds`, together with
`release_digest == expected_digest`.

### 1.4 Proof certificate (new in Task 5)

Until now the proof was a boolean and two digests. To audit it, someone had to re-run the whole engine
and trust it. Now the report carries a **certificate** that lists every commit in R with the set that
justifies it:

```json
{
  "certificate_version": 1,
  "statement": "Release == (Approved - Rejected - ForeignTestArtifacts) + AssemblyMerges + GovernanceCommits",
  "holds": true,
  "base_sha": "…", "release_sha": "…",
  "approved":   [{"feature_id": "PAYMENT", "version": "2.3.0", "commit_sha": "…"}],
  "rejected":   {"REPORTING": ["…"]},
  "integration": {"origin/test": "…", "origin/stage": "…", "origin/RS19112026": "…"},
  "governance_files": ["release-data/release-manifest.yaml", "…"],
  "release_digest": "sha256 over the sorted SHAs of R",
  "counts":  {"APPROVED": 3, "ASSEMBLY_MERGE": 2, "GOVERNANCE": 0, "REJECTED": 0, "TEST_ARTIFACT": 0, "UNATTRIBUTED": 0},
  "entries": [{"sha": "…", "class": "APPROVED", "features": ["PAYMENT"]},
              {"sha": "…", "class": "ASSEMBLY_MERGE"}],
  "certificate_digest": "sha256 over the canonical JSON of everything above"
}
```

Entry classes:

- Accepted: `APPROVED` (with the features whose approved SHA reaches the commit), `ASSEMBLY_MERGE`,
  `GOVERNANCE`.
- Violations: `REJECTED` (with the feature), `TEST_ARTIFACT`, `UNATTRIBUTED`.
- Flags: `CHERRY_PICK_OF:<sha>` and `MANUAL_MERGE_RESOLUTION`.

Copies found by rule 10 also carry `CHERRY_PICK_OF:<sha>`. A blocked release still gets a certificate. It names each foreign commit and its class, so the release
manager knows exactly what to remove.

### 1.5 Independent re-check

`verify_release_certificate.py` re-checks the certificate. It does **not** import the classification
code; it uses only git and the SHAs recorded in the certificate. So a defect in the engine, or a hand
edit of the report, cannot pass silently. It checks:

1. **Integrity:** `certificate_digest` matches the content (`CERT_TAMPERED`).
2. **Coverage:** the entries are exactly rev-list(release) − base: nothing hidden, nothing invented
   (`CERT_COVERAGE`, `CERT_DIGEST`).
3. **Claims:** each entry's class is true in git.
   - An `APPROVED` commit is reachable from the approved SHA it names.
   - A `GOVERNANCE` commit is a non-merge that touches only governance files.
   - An `ASSEMBLY_MERGE` is a merge whose parents are all certified or on base, with no content of its
     own.

   Errors: `CERT_*_CLAIM`.
4. **Exclusion, recomputed:**
   - R ∩ (rev-list(rejected tips) − base − approved SHAs) = ∅ (`CERT_REJECTED_PRESENT`).
   - R ∩ (merges and direct commits on the shared branches' first-parent chains) = ∅
     (`CERT_TEST_PRESENT`).
5. **Completeness:** every approved SHA is in the release (`CERT_INCOMPLETE`).
6. **Freshness:** `--expect-release-ref` still points at the certified commit (`CERT_STALE`). This
   catches a commit pushed after the gate.

Recomputing the exclusions means that even if someone forges the certificate and recomputes its digest,
it still fails when the release really contains rejected or test commits. This is covered by tests.

---

## 2. Pseudo logic

```text
INPUT  base, release, approved[(feature, sha)], rejected[(feature, sha)], shared_refs, uat_refs (production)
OUTPUT report{valid, errors, proof{holds, digests}, certificate}

require full history (not shallow); resolve base, release, every shared ref     # fail closed

# Approved feature versions
for f in approved:
    A[f]  = rev_list(f.sha) - B
    FP[f] = first_parent(f.sha) - B
Aall = ⋃ A[f]

# Rejected features (including what a test->feature merge carried into an approved feature)
for r in rejected (grouped per feature):
    F[r] = rev_list(r.tips) - B - approved shas
    for f in approved:
        leaked = (A[f] ∩ first_parent(r.tips)) - FP[f]
        if leaked: error CONTAMINATED_APPROVAL; F[r] |= leaked
F = ⋃ F[r]

# Foreign test artifacts
T_merge  = ⋃ merges on first_parent(shared) - B
T_direct = ⋃ non-merges on first_parent(shared) - B - approved/rejected tips
T = T_merge ∪ T_direct
for f in approved:
    if A[f] ∩ T                               : error TEST_MERGE_IN_APPROVED, record incident
    if A[f] has merge/squash message of shared : error TEST_MERGE_IN_APPROVED, record incident
if production:
    for f in approved: f.sha must be a merged parent on stage/RS[0-9]*   else error UNTESTED_APPROVAL

Allowed = Aall - F - T
R = rev_list(release) - B

for f in approved: f.sha ancestor of release      else error MISSING_APPROVED_FEATURE
if R ∩ F[r]: error REJECTED_CONTENT_INCLUDED
if R ∩ T:    error TEST_ARTIFACTS_INCLUDED

U = R - Allowed - F - T
G = {c ∈ U : one parent and changed_paths(c) ⊆ governance_files}
M = {c ∈ U - G : ≥2 parents and every parent ∈ Allowed ∪ mergesOf(U) ∪ G ∪ B}
if U - G - M:                 error UNATTRIBUTED_COMMITS
for m in M with own content:  error MANUAL_MERGE_RESOLUTION (strict)

squash = {c ∈ T_direct : patch_id(c) == net_patch_id(base..approved sha)}      # allowed squash deploys
if patch_id(R - F - T_direct) ∩ patch_id(F ∪ (T_direct - squash)):  error CHERRY_PICKED_FORBIDDEN_CHANGE

holds = no errors AND R == Allowed ∪ M ∪ G
certificate = for c in sorted(R): class(c) ∈ {APPROVED, ASSEMBLY_MERGE, GOVERNANCE,
                                              REJECTED, TEST_ARTIFACT, UNATTRIBUTED} + flags
certificate.digest = sha256(canonical(certificate))
```

Independent re-check (verify_release_certificate.py):

```text
INPUT certificate, repository, expected release ref (optional)
fail if digest(certificate) != certificate.digest           CERT_TAMPERED
fail if not certificate.holds                               CERT_NOT_PROVEN
R = rev_list(certificate.release) - certificate.base
fail if {e.sha} != R or sha256(sorted R) != release_digest  CERT_COVERAGE / CERT_DIGEST
fail if any class ∉ {APPROVED, ASSEMBLY_MERGE, GOVERNANCE} or any flag   CERT_VIOLATION
for e in entries: re-prove the class claim from git         CERT_*_CLAIM
fail if R ∩ (rev_list(rejected) - base - approved) ≠ ∅      CERT_REJECTED_PRESENT
fail if R ∩ (merges ∪ direct on first_parent(shared)) ≠ ∅   CERT_TEST_PRESENT
fail if an approved sha is not in the release               CERT_INCOMPLETE
fail if expected ref ≠ certificate.release                  CERT_STALE
```

---

## 3. Worked example (test fixture topology, illustrative names)

```text
feature/payment:   c0 - P1 - P2 (UAT PASSED) - M_bad (test merged in!) - P3
feature/customer:  c0 - C1      (UAT PASSED)
feature/reporting: c0 - R1 - R2 (UAT FAILED)
test:              c0 - Mp - Mc - Mr - T1 (temporary debug config)
```

| Release | R | Certificate | Result |
|---|---|---|---|
| RP built from P2 and C1 | P1, P2, C1, 2 merges | APPROVED ×3, ASSEMBLY_MERGE ×2 | holds; re-check PASS |
| RP built from the feature/payment HEAD | + M_bad, P3, Mp, Mc, Mr, T1, R1, R2 | R1, R2 → REJECTED (REPORTING); Mp, Mc, Mr, T1 → TEST_ARTIFACT; P3 → UNATTRIBUTED | BLOCKED; re-check fails with CERT_NOT_PROVEN, CERT_VIOLATION, CERT_REJECTED_PRESENT, CERT_TEST_PRESENT |
| Good RP + a direct "quick fix" commit | + 1 | UNATTRIBUTED | BLOCKED |
| Good RP + a manifest-only commit | + 1 | GOVERNANCE | holds |

---

## 4. Operation

- **CI:** the production gate runs `validate_release.py --verify-git`, which writes
  `production-gate-validation.json` with the certificate inside. The next step re-checks that
  certificate and appends `RELEASE_CERTIFICATE_VERIFICATION` to the hash-chained audit log. Both
  files are uploaded as the audit artifact (400-day retention).
- **Release manager, on any full clone and with no hooks:**

  ```bash
  git fetch --all --prune --unshallow 2>/dev/null || git fetch --all --prune
  python scripts/verify_release_certificate.py --repo . \
      --certificate production-gate-validation.json --expect-release-ref origin/RP01122026
  ```

  Exit code 0 means verified, 1 means failed (the error codes are listed in the script's header),
  2 means a usage or infrastructure error.
- **Bootstrap:** the gate runs trusted tooling from the PR base. So the new step works only after this
  script is on `main`; until then the gate's run of it fails closed (the file is missing).

---

## 5. Limits (stated honestly)

| Limit | Effect | Mitigation |
|---|---|---|
| **G1:** a shared branch imported with an edited squash message, or with a custom-message merge after which test was reset | no commit identity or message is left to recognise; the commits look like ordinary feature work | UAT on the exact SHA; reviewer on the feature PR; content-level check proposed in governance-enhancements §14 (open) |
| The re-check does not repeat rules 4, 6, 7 and 8 or the manifest/registry checks | a certificate proves the commit-set equation, not the UAT decisions | the gate runs validate_release.py first; re-run it for a full check |
| `certificate_digest` is a hash, not a signature | it proves the content is consistent, not who made it | the CI run, the artifact retention and the hash-chained audit log identify the producer; signing (e.g. Sigstore) is open |
| Recorded integration tips are point-in-time | a later re-check uses the tips as they were when certified | intended: it re-checks the decision that was made |
| Commit author identity comes from git config | "who" in incidents is not authenticated | GitHub audit log of the push |
| Not yet run on the client GHES (M1) | the workflow wiring is untested on the real server | sandbox run, acceptance M1 |
