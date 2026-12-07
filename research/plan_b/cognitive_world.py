"""Frozen synthetic environment. The planner gets tool responses, never the scoring labels."""
from dataclasses import dataclass
from random import Random

from .cognitive_tools import Tool, ToolGrant
from .evaluate import synthetic_case

# Separate manifests. These fixed seeds are synthetic evaluation scenarios, not business data.
DEVELOPMENT = ((17, "single"), (23, "hidden"), (31, "bad_frame"))
FINAL = ((42311, "single"), (85081, "single"), (92147, "compound"), (27631, "compound"),
         (55313, "bad_frame"), (72307, "bad_frame"), (31039, "unidentifiable"), (69661, "unidentifiable"))


@dataclass(frozen=True)
class World:
    payload: dict
    grant: ToolGrant
    tools: tuple
    truth_variables: frozenset
    truth_focus: frozenset
    incorrect_frame: bool
    cannot_resolve: bool


def world(seed, kind):
    rng = Random(seed)
    variables = list(dict.fromkeys(f"node{rng.randrange(100, 999)}" for _ in range(10)))[:4]
    latent = frozenset(variables[:2] if kind == "compound" else
                       () if kind == "unidentifiable" else variables[:1])
    observed = set(variables[:3])
    # Distribution data do not encode which alternate mechanism is true.
    dossier = synthetic_case("unknown", seed, base_time=10000 + seed)
    for group in dossier.payload["cohorts"].values():
        if kind != "bad_frame":
            group.clear()
    input_alert = dossier.payload["event"]
    input_alert["claim"] = "Business report attributes the apparent change to the legacy volume measure."
    input_alert["current"] = input_alert["baseline"] + 100
    anomaly = f"phenomenon{seed}"
    # The exploratory signal is confounded: decoy candidates also cross the discovery threshold.
    discovery = {key: (rng.randrange(15, 19) if key in observed else rng.randrange(3, 7)) for key in variables}
    intervention = {key: rng.randrange(15, 19) if key in latent else rng.randrange(1, 5) for key in variables}

    def survey(_scope, _params):
        return {"signals": {key: value for key, value in discovery.items() if value >= 12},
                "phenomena": {anomaly: sum(discovery.values())}}

    def verification(_scope, params):
        node = params["node"]
        alone = intervention[node]
        if kind == "unidentifiable":
            return {"signals": {"change": None}}
        return {"signals": {"change": alone}}

    def baseline(_scope, _params):
        return {"signals": {"increase_exposure": False}}

    specs = (
        Tool("cross_section", "toy_world", "frozen_v1", "Scout for changes across observed nodes", (), survey,
             probe=(), family="discovery"),
        Tool("replicated_check", "toy_world", "frozen_v1", "Measure change in an independently replicated node",
             (("node", tuple(sorted(variables))),), verification, strength=2, cost=3, family="independent-check"),
        Tool("check_original", "toy_world", "frozen_v1", "Verify the initial aggregate account", (), baseline,
             strength=2, family="alert-check"),
    )
    grant = ToolGrant(dossier.scope, frozenset((tool.source, tool.name) for tool in specs))
    return World(dossier.payload, grant, specs, latent, frozenset({anomaly}),
                 kind == "bad_frame", kind == "unidentifiable")
