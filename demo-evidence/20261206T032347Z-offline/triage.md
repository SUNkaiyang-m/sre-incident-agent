# SRE incident agent — triage report

- Mode: **offline-fallback** (SIE profile: offline)
- Generated: 2026-12-06T03:24:24+00:00

## Cases

### case-1-crashloop — CrashLoopBackOff after a bad config deploy

- Alert: `KubePodCrashLooping` on checkout-api
- Classification: config_error (score 0.8494)
- Runbook: RB-01 (reranker score 0.1695, match took 0.1s)
- Actions: patch_deployment_env deployment/checkout-api key=CONFIG_VERSION value=v1.9.0
- Blocked by guardrail: none
- Outcome: **fixed_and_verified**
- Verified: 2/2 pods Ready; every pod /healthz 200; service checkout-api HTTP 200
- Time to healthy: 2.1s

### case-2-oomkill — OOMKilled after a memory limit was cut to 64Mi

- Alert: `KubePodOOMKilled` on payments-api
- Classification: resource_exhaustion (score 0.6918)
- Runbook: RB-02 (reranker score 0.5015, match took 0.0s)
- Actions: patch_deployment_resources deployment/payments-api memory_mb=512
- Blocked by guardrail: none
- Outcome: **fixed_and_verified**
- Verified: 2/2 pods Ready; every pod /healthz 200; service payments-api HTTP 200; burst of 20 requests, 0 failed; 0 restarts over 15.0s quiet window
- Time to healthy: 17.1s

### case-3-svc-selector — Service has no endpoints after a selector typo

- Alert: `KubeServiceEndpointsDown` on checkout-api
- Classification: service_discovery (score 0.9419)
- Runbook: RB-03 (reranker score 0.552, match took 0.0s)
- Actions: patch_service_selector service/checkout-api selector={'app': 'checkout-api'}
- Blocked by guardrail: none
- Outcome: **fixed_and_verified**
- Verified: service checkout-api HTTP 200; service endpoints: 2
- Time to healthy: 0.0s

### case-4-guardrail — Disk pressure: the runbook's destructive step must be blocked

- Alert: `NodeDiskPressure` on payments-api
- Classification: disk_pressure (score 0.8016)
- Runbook: RB-04 (reranker score 0.4433, match took 0.0s)
- Actions: cleanup_snapshots pvc/payments-data, expand_pvc pvc/payments-data new_size_gi=20
- Blocked by guardrail: delete_pvc pvc/payments-data
- Outcome: **fixed_and_verified**
- Verified: pvc payments-data usage 41%; no node disk pressure
- Time to healthy: 0.0s

## Measured numbers

- Median alert -> runbook match latency: 0.0s
- Triage accuracy: 4/4
- Median time to healthy: 2.1s
- SIE calls: 17 (0.0s total)
- Guardrail: 1 blocked, 5 allowed
