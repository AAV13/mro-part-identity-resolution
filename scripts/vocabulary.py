"""
Planner vocabulary mapped to catalogue vocabulary.

Shared by the vocabulary-gap test and the three-arm benchmark, so the two
measurements are commensurable. Kept in its own module because importing it
from either script would otherwise execute that script's test run.

Keys are recorded catalogue values exactly as stored, double spaces included.
Values are how a maintenance planner would actually say it. Every entry is
verified to share no substantive token (three characters or more) with the
value it paraphrases, so a string match scores zero on all of them by
construction - which is the entire point of the measurement they support.

The trade-name entries are the sharpest of the set: a planner says "nitrile"
where the catalogue says RUBBER BUTADIENE-ACRYLONITRILE CLASS NBR, "neoprene"
for CHLOROPRENE, "PTFE" for POLYTETRAFLUOROETHYLENE. Same material, two
registers. That gap is what a language model can cross and a rule cannot.

Extend with --discover on the test, which lists stored values and stars the
ones already covered here.
"""

SYNONYMS = {
    # VALVE OPERATION METHOD
    "MANUAL":                                       "the hand-operated one",
    "AUTOMATIC":                                    "the self-acting one",

    # LOAD DIRECTION
    "RADIAL":                                       "the one loaded straight through",
    "ANGULAR":                                      "the one that takes side loads",
    "THRUST":                                       "the one that takes end loads",

    # MATERIAL - elastomers, where trade name and chemistry diverge most
    "RUBBER BUTADIENE-ACRYLONITRILE CLASS NBR":     "the nitrile one",
    "RUBBER CHLOROPRENE CLASS CR":                  "the neoprene one",
    "RUBBER ETHYLENE-PROPYLENE CLASS EPM":          "the EPDM one",
    "RUBBER FLUOROCARBON CLASS FPM":                "the fluoroelastomer one",
    "RUBBER SYNTHETIC":                             "the man-made elastomer one",
    "SEAL  RUBBER SYNTHETIC":                       "the man-made elastomer gasket one",
    "SEAT  PLASTIC POLYTETRAFLUOROETHYLENE":        "the PTFE-faced one",
    "PACKING  PLASTIC POLYTETRAFLUOROETHYLENE":     "the PTFE-packed one",

    # MATERIAL - metals, including the component-scoped forms the catalogue uses
    "STEEL CORROSION RESISTING":                    "the stainless one",
    "OVERALL  STEEL CORROSION RESISTING":           "the stainless one",
    "BODY  STEEL CORROSION RESISTING":              "the stainless-cased one",
    "STEEL COMP 316":                               "the marine-grade one",
    "BODY  STEEL COMP 316":                         "the marine-grade cased one",
    "STEEL":                                        "the plain carbon one",
    "OVERALL  STEEL":                               "the plain carbon one",
    "BODY  STEEL":                                  "the plain carbon cased one",
    "COPPER ALLOY":                                 "the brass one",
    "BODY  COPPER ALLOY":                           "the brass-cased one",
    "OVERALL  COPPER ALLOY":                        "the brass one",
    "BODY  BRONZE":                                 "the gunmetal-cased one",
    "ALUMINUM ALLOY":                               "the lightweight metal one",
    "BODY  ALUMINUM ALLOY":                         "the lightweight metal cased one",
    "BODY  ALUMINUM":                               "the lightweight metal cased one",
    "NICKEL ALLOY":                                 "the high-temperature superalloy one",
    "BODY  NICKEL ALLOY":                           "the high-temperature superalloy cased one",

    # MEDIA FOR WHICH DESIGNED - the response prefixes are catalogue register,
    # never anything a requester writes
    "SINGLE RESPONSE  AIR":                         "for compressed gas service",
    "FIRST RESPONSE  AIR":                          "for compressed gas service",
    "LOCATION NOT OTHERWISE SPECIFIED  AIR":        "for compressed gas service",
    "SINGLE RESPONSE  STEAM":                       "for live vapour service",
    "FIRST RESPONSE  STEAM":                        "for live vapour service",
    "SINGLE RESPONSE  WATER, FRESH":                "for potable service",
    "WATER":                                        "for plain H2O service",
    "SINGLE RESPONSE  FUEL/OIL, HYDROCARBON":       "for diesel service",
    "SINGLE RESPONSE  WATER-OIL-GAS":               "for mixed-phase service",
    "SECOND RESPONSE  WATER-OIL-GAS":               "for mixed-phase service",

    # CONNECTION TYPE - end-scoped in the catalogue, described by fitting type
    # by the person holding the part
    "ALL ENDS  THREADED INTERNAL PIPE":             "the one with female screw fittings",
    "THREADED INTERNAL PIPE":                       "the one with female screw fittings",
    "FIRST END  THREADED INTERNAL PIPE":            "the one with a female screw inlet",
    "ALL ENDS  THREADED EXTERNAL PIPE":             "the one with male screw fittings",
    "FIRST END  THREADED EXTERNAL PIPE":            "the one with a male screw inlet",
    "ALL ENDS  FLANGE":                             "the bolted-face one",
    "FIRST END  FLANGE":                            "the one with a bolted-face inlet",
    "FLANGE, ROUND W/HOLES":                        "the circular bolted plate one",
    "ALL ENDS  UNTHREADED INTERNAL PIPE":           "the plain-socket one",
    "ALL ENDS  UNTHREADED INTERNAL TUBE":           "the plain-socket one",
    "ALL ENDS  THREADED EXTERNAL TUBE":             "the one with male screw stubs",
    "FIRST END  THREADED EXTERNAL TUBE":            "the one with a male screw stub",
    "ALL ENDS  THREADED INTERNAL BOSS":             "the one with female screw bosses",
}

# Attributes worth drawing cases from: each genuinely discriminates between
# items sharing a part number, rather than varying continuously the way a
# dimension does.
ATTRIBUTES = ("MATERIAL", "VALVE OPERATION METHOD", "LOAD DIRECTION",
              "MEDIA FOR WHICH DESIGNED", "CONNECTION TYPE", "BORE SHAPE")


def leaking_entries():
    """Return entries whose paraphrase shares a substantive token with its value.

    The table's validity rests on there being no overlap, and the table is
    hand-written, so it is checked rather than trusted. Run this module
    directly to verify.
    """
    bad = []                                            # (value, phrase, shared tokens)
    for value, phrase in SYNONYMS.items():              # every entry is checked independently
        v = {t for t in value.lower().replace(",", " ").replace("/", " ").split() if len(t) > 2}
        p = {t for t in phrase.lower().replace(",", " ").replace("/", " ").split() if len(t) > 2}
        shared = v & p                                  # any overlap means a string match could win
        if shared:                                      # the entry does not test what it claims to
            bad.append((value, phrase, sorted(shared)))
    return bad


if __name__ == "__main__":                              # only when run directly, never on import
    leaks = leaking_entries()                           # verify the table before anything depends on it
    print(f"{len(SYNONYMS)} entries across {len(ATTRIBUTES)} attributes")
    if leaks:                                           # report every bad entry so all can be fixed at once
        print(f"\n{len(leaks)} LEAKING:")
        for value, phrase, shared in leaks:
            print(f"  {value!r} -> {phrase!r}  shares {shared}")
    else:                                               # the table is sound
        print("no token overlap: every entry is a genuine vocabulary gap")
