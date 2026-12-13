"""CUBE load & scalability benchmark harness (v1, data plane).

See ``benchmarks/STRATEGY.md`` for the design rationale. The package is organized
as small single-responsibility modules. Pure logic is separated from side-effecting
adapters::

    pure logic   units, topologies, classifier, metrics, escalation
    adapters     chris_api, docker_client, stats_sampler, executor, poller,
                 environment, recovery

Everything is wired together only in the composition root (``run_bench``).
"""
