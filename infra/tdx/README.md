# TDX Trust Domain

## Scripts

- `create-td.sh` — Records a trust-domain configuration descriptor (labels the platform `simulated` on non-TDX hardware)
- `attest.sh` — Collects platform evidence (TPM PCRs, SGX device nodes, dmesg TDX module, `tdx_host_platform` CPU flag, configfs-tsm) and, when `ITA_API_KEY` is set, runs the Intel Trust Authority v2 appraisal flow: `GET /appraisal/v2/nonce` → `POST /appraisal/v2/attest` with the quote + verifier nonce → verdict extracted from the signed token's claims (recorded without signature verification — full JWKS verification is the consumer's job). The report and summary always state the honest evidence level; `ita-verified` is claimed only when a signed token actually came back. Runs from any working directory (it relocates itself to the repo root).
- `verify-quote.sh` — Offline check of the attestation report. Passes only `OK`/`UpToDate` (real), `platform-measured` (partial — labeled as insufficient for production claims), or `simulated`; everything else — including `unmeasured`/`unknown` from a failed ITA call — **exits 1**.

## Attestation levels (in `attestation-report.json`)

`none` → `tpm` / `tpm-sysfs` → `sgx-device` → `tdx-module` → `tdx-host-confirmed` (CPU flag) → `td-enclave` (TD guest detected) → `tdx-quote` → `ita-verified` (signed ITA token received)

## Requirements

- **TDX hardware**: Intel Xeon with TDX enabled (for real quotes; the evidence ladder degrades honestly elsewhere)
- **ITA_API_KEY**: Intel Trust Authority API key in `.env` (without it the script records platform evidence only — no quote appraisal)
- **Simulation mode**: non-TDX hosts get an explicitly labeled report (`tcb_status: unmeasured`) that `verify-quote.sh` rejects

## Files generated (all gitignored)

- `td-config.json` — Trust domain descriptor (committed demo copy is labeled `simulated`)
- `attestation-report.json` — Composite report (same schema in ITA and platform-evidence branches)
- `attestation-summary.txt` — Human-readable summary
- `ita-response.json` — Raw ITA attest response (the receipt-contract debug trail)
- `.td-running` — Sentinel file
