"""Handwritten examples based on docs/research/research-map-evidence.md."""

from .schema import ExperimentNode, ResearchMap, SourceCitation


def m2n2_example() -> ResearchMap:
    return ResearchMap(
        id="m2n2",
        title="M2N2 mate selection",
        has_code=True,
        executable=True,
        sources=[
            SourceCitation(
                "m2n2-v1",
                "Competition and Attraction Improve Model Fusion",
                "https://arxiv.org/html/2508.16204v1#S3.SS3",
                section="3.3",
                equation="Eq. 4",
                code_ref="SakanaAI/natural_niches/natural_niches_fn.py::sample_parents",
                notes="João Abrantes, Robert Tjarko Lange and Yujin Tang (2025). "
                "Complementarity motivates the simulation. DataForge supplies the toy data and alternatives.",
            )
        ],
        nodes=[
            ExperimentNode(
                "mate-selection",
                "Choose a partner for A",
                sources=["m2n2-v1"],
                executable=True,
                parameters={
                    "rule": "complementarity",
                    "rules": ["highest_score", "complementarity", "uniform"],
                },
                notes="Run the 8-question CPU simulation in m2n2_sim.simulate_m2n2. "
                "Pair coverage does not predict merged model accuracy.",
            )
        ],
    )


def no_code_example() -> ResearchMap:
    return ResearchMap(
        id="paper-only",
        title="Read M2N2 without running code",
        has_code=False,
        executable=False,
        sources=[
            SourceCitation(
                "method",
                "Competition and Attraction Improve Model Fusion",
                "https://arxiv.org/html/2508.16204v1#S3.SS3",
                section="3.3",
                equation="Eq. 4",
                notes="Abrantes, Lange and Tang (2025). What does the sampling probability measure?",
            ),
            SourceCitation(
                "results",
                "Competition and Attraction Improve Model Fusion",
                "https://arxiv.org/html/2508.16204v1#S4.SS2",
                section="4.2, Table 1",
                notes="Compare the published ablations across three runs. No implementation is bundled.",
            ),
        ],
        nodes=[
            ExperimentNode(
                "read", "Compare method and evidence", sources=["method", "results"]
            )
        ],
    )
