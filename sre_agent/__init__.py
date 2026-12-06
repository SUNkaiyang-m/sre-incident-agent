"""SRE incident agent: one agent that watches a (simulated) Kubernetes
cluster, matches alerts to runbooks with SIE, proposes fixes, applies them
only after human approval, and lets a guardrail veto destructive actions.
"""

__version__ = "0.1.0"
