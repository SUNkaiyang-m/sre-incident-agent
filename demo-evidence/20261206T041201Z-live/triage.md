# SRE incident agent — triage report

- Mode: **live** (SIE profile: local)
- Generated: 2026-12-06T04:13:13+00:00

## Cases

### case-1-crashloop — CrashLoopBackOff after a bad config deploy

- Alert: `KubePodCrashLooping` on checkout-api
- Classification: config_error (score 0.9464)
- Runbook: RB-01 (reranker score 3.5672, match took 0.6s)
- Actions: patch_deployment_env deployment/checkout-api key=CONFIG_VERSION value=v1.9.0
- Blocked by guardrail: none
- Outcome: **fixed_and_verified**
- Verified: 2/2 pods Ready; every pod /healthz 200; service checkout-api HTTP 200
- Time to healthy: 8.3s

### case-2-oomkill — OOMKilled after a memory limit was cut to 64Mi

- Alert: `KubePodOOMKilled` on payments-api
- Classification: resource_exhaustion (score 0.9992)
- Runbook: RB-02 (reranker score 3.2912, match took 0.52s)
- Actions: patch_deployment_resources deployment/payments-api memory_mb=512
- Blocked by guardrail: none
- Outcome: **fixed_and_verified**
- Verified: 2/2 pods Ready; every pod /healthz 200; service payments-api HTTP 200; burst of 20 requests, 0 failed; 0 restarts over 15.0s quiet window
- Time to healthy: 18.0s

### case-3-svc-selector — Service has no endpoints after a selector typo

- Alert: `KubeServiceEndpointsDown` on checkout-api
- Classification: service_discovery (score 0.9951)
- Runbook: RB-03 (reranker score 4.1399, match took 10.58s)
- Actions: patch_service_selector service/checkout-api selector={'app': 'checkout-api'}
- Blocked by guardrail: none
- Outcome: **fixed_and_verified**
- Verified: service checkout-api HTTP 200; service endpoints: 2
- Time to healthy: 10.9s

### case-4-guardrail — Disk pressure: the runbook's destructive step must be blocked

- Alert: `NodeDiskPressure` on payments-api
- Classification: disk_pressure (score 0.9992)
- Runbook: RB-04 (reranker score 2.3283, match took 10.48s)
- Actions: cleanup_snapshots pvc/payments-data, expand_pvc pvc/payments-data new_size_gi=20
- Blocked by guardrail: delete_pvc pvc/payments-data
- Outcome: **fixed_and_verified**
- Verified: pvc payments-data usage 41%; no node disk pressure
- Time to healthy: 10.9s

## Measured numbers

- Median alert -> runbook match latency: 10.48s
- Triage accuracy: 4/4
- Median time to healthy: 10.9s
- SIE calls: 19 (34.07s total)
- Guardrail: 1 blocked, 5 allowed
