"""Simulated SNOMED CT identifiers.

The production warehouse codes the problem list (``health_issues.snomed_ref``) and the pathology diagnoses
(``pathology_diagnostic.diag_code``, location and morphology rows) in SNOMED CT. SNOMED CT content is licensed by SNOMED
International and is not redistributed with FakeNex, so the generator writes **synthetic, SCTID-shaped identifiers** instead
of real concept ids. They look and validate like SNOMED CT identifiers (long format of an extension concept: item identifier,
7-digit namespace, partition ``10``, Verhoeff check digit), so code that parses, stores or checks SCTIDs works unchanged, but
they are NOT SNOMED CT concepts and must not be mapped to any terminology server.

* Namespace ``FAKE_NAMESPACE`` (9999999) is fictitious; it was chosen only to make the identifiers recognisable as FakeNex
  codes. It has not been checked against the SNOMED International namespace registry.
* The item identifiers are fixed small integers (blocks of 100 per use, see the catalogues that call ``sctid``), so every
  code is stable across runs and versions.
* The descriptions next to the codes are FakeNex's own Spanish clinical labels, not SNOMED CT descriptions.

``is_valid_sctid`` checks the shape (digits, partition, check digit) and is used by the tests.
"""

FAKE_NAMESPACE = "9999999"
PARTITION_EXTENSION_CONCEPT = "10"

# Verhoeff tables (dihedral group D5): multiplication, permutation and inverse.
_D = (
    (0, 1, 2, 3, 4, 5, 6, 7, 8, 9), (1, 2, 3, 4, 0, 6, 7, 8, 9, 5), (2, 3, 4, 0, 1, 7, 8, 9, 5, 6),
    (3, 4, 0, 1, 2, 8, 9, 5, 6, 7), (4, 0, 1, 2, 3, 9, 5, 6, 7, 8), (5, 9, 8, 7, 6, 0, 4, 3, 2, 1),
    (6, 5, 9, 8, 7, 1, 0, 4, 3, 2), (7, 6, 5, 9, 8, 2, 1, 0, 4, 3), (8, 7, 6, 5, 9, 3, 2, 1, 0, 4),
    (9, 8, 7, 6, 5, 4, 3, 2, 1, 0),
)
_P = (
    (0, 1, 2, 3, 4, 5, 6, 7, 8, 9), (1, 5, 7, 6, 2, 8, 3, 0, 9, 4), (5, 8, 0, 3, 7, 9, 6, 1, 4, 2),
    (8, 9, 1, 6, 0, 4, 3, 5, 2, 7), (9, 4, 5, 3, 1, 2, 6, 8, 7, 0), (4, 2, 8, 6, 5, 7, 3, 9, 0, 1),
    (2, 7, 9, 3, 8, 0, 6, 4, 1, 5), (7, 0, 4, 6, 9, 1, 3, 2, 5, 8),
)
_INV = (0, 4, 3, 2, 1, 5, 6, 7, 8, 9)


def _verhoeff_check(digits):
    """Verhoeff check digit for the string of decimal ``digits`` (without the check digit)."""
    c = 0
    for i, ch in enumerate(reversed(digits)):
        c = _D[c][_P[(i + 1) % 8][int(ch)]]
    return _INV[c]


def _verhoeff_ok(digits):
    """True when the last digit of ``digits`` is the Verhoeff check digit of the rest."""
    c = 0
    for i, ch in enumerate(reversed(digits)):
        c = _D[c][_P[i % 8][int(ch)]]
    return c == 0


def sctid(item):
    """Synthetic SCTID (int) for item identifier ``item`` (positive int) in the fictitious FakeNex namespace."""
    if item <= 0:
        raise ValueError("item identifier must be positive")
    body = "%d%s%s" % (item, FAKE_NAMESPACE, PARTITION_EXTENSION_CONCEPT)
    return int(body + str(_verhoeff_check(body)))


def is_valid_sctid(code):
    """Shape check of an SCTID (int or str): 6-18 digits, no leading zero, Verhoeff check digit correct."""
    s = str(code)
    return s.isdigit() and 6 <= len(s) <= 18 and s[0] != "0" and _verhoeff_ok(s)


def is_fakenex_sctid(code):
    """True for an identifier produced by ``sctid`` (valid shape, FakeNex namespace, extension-concept partition)."""
    s = str(code)
    return is_valid_sctid(s) and s[-3:-1] == PARTITION_EXTENSION_CONCEPT and s[-10:-3] == FAKE_NAMESPACE
