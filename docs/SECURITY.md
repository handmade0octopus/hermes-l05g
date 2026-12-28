If you find a security issue in this repo's bridge or tooling (including the Wi-Fi
root tool in `unlock/wifi/` or its rollback/key handling), please open a GitHub
issue (do not include tokens, Wi-Fi credentials, `didkey`, serial numbers, MAC
addresses or raw private voice recordings in the report). Never run Wi-Fi root
(`l05g_root.py`) or `harden_ssh.sh` against speakers you do not own.

---

## 8. Legal scope and abuse contact

### 8.1 Purpose and authorization boundary

This repository is an independent interoperability and security-research project
for owners of Xiaomi L05G speakers. We do not sell pre-rooted devices, access other
people's speakers, or interact with Xiaomi's cloud servers using the exploits
described here. Development and all live tests documented in this repository were
performed on our own hardware.

**Authorized use:** only devices you own, or another person's device with that
owner's explicit prior permission, on a network you are authorized to use.
**Prohibited by this project:** any use against third-party speakers without
permission, on shared or public networks without authorization, or against vendor
cloud infrastructure or other users' accounts. Accessing a system "without
authorization" is the core element of computer-misuse offences (for example
Polish Penal Code Art. 267 and the US CFAA); owner-authorized administration of
your own hardware is a fundamentally different activity.

### 8.2 Copyright, trade secrets and interoperability

- We distribute **our own source code** under MIT and our own Polish wake-word
  weights under MIT. This repository contains **no Xiaomi ELF binaries, no
  firmware images and no NAND/MTD partition dumps**.
- Reverse engineering for observation, testing and interoperability with an
  independently written program is permitted under Software Directive
  2009/24/EC (in Poland: Copyright Act Art. 75; Art. 76 invalidates conflicting
  contract terms for Art. 75(2)-(3) exceptions) and similar rules elsewhere
  (for example DMCA 17 U.S.C. §1201(f) in the US). Information we publish about
  interfaces, protocols and required offsets is limited to what independent
  software needs to interoperate with the hardware on the documented build.
- Trade-secret rules likewise recognize lawful reverse engineering of products
  lawfully acquired without confidentiality restrictions (in Poland: Unfair
  Competition Act Art. 11(7)). Do not sign an NDA or confidentiality agreement
  with a vendor and then assume it does not apply to you.
- Third-party code and models are included or used only under their own licenses,
  with notices preserved (`THIRD_PARTY.md`, `unlock/wifi/ATTRIBUTION.txt`,
  `server/models/LICENSE-hermes-agent.txt`, `LICENSES/`). Wilga TTS is an external
  non-commercial (CC BY-NC 4.0) runtime dependency — not bundled — and its
  non-commercial restriction applies to using Wilga itself, not to MIT code in
  this repository.

### 8.3 Vulnerability disclosure posture and dual-use tool design

- `unlock/wifi/` chains **public n-day vulnerabilities from 2021**
  (`CVE-2021-30599` / crbug 1234770 and `CVE-2021-38002` / crbug 1260940), long
  patched in upstream Chromium and already described in public security research
  (including MIT-licensed public PoC patterns). **This repository does not
  disclose a new zero-day vulnerability.**
- We frame and build the chain as a **defensive owner-unlock tool**: it turns off
  exposure to an unpatchable Chromium 86 stack on a home network and replaces
  insecure default access (blank-password Dropbear `-B`) with key-only ECDSA SSH
  (`-s`, never `-B`), generates fresh keys, removes its temporary files and offers
  a clean `uninstall` rollback.
- Built-in friction against untargeted abuse: explicit required `--target-ip`
  (no default IP, no subnet scanner, no Internet-wide scanning, no self-spreading),
  default firmware-build preflight (`1.52.272222`) before executing exploit code.
- We are aware that rules governing distribution of dual-use tools differ by
  jurisdiction and interpretation (for example Polish Penal Code Art. 269b §1 and
  §1a as amended effective 21 July 2026, and DMCA §1201(a)(2) vs §1201(f)/(j) in the
  US). We publish source code for owners' interoperability and security research
  in the belief that this disclosure has substantial legitimate value and net
  security benefit (consistent with GitHub's policy on dual-use security
  research). A disclaimer never legalizes misuse: users are responsible for
  complying with the laws of their jurisdiction.

### 8.4 Copyrighted media, DRM and cloud terms

- Root access is not a copyright license. Never use the speaker, the overlay or
  `music_server.py` to bypass DRM, paywalls or technical access controls on
  copyrighted works, or to redistribute protected recordings or broadcasts to
  third parties. Play only media streams and URLs you are entitled to access,
  and respect streaming platforms' terms of service (which may restrict
  downloading outside official apps even where local playback itself is lawful).
- Changing firmware or disabling stock Cast/cloud services may violate cloud
  service terms as a matter of contract and can end manufacturer cloud service
  for your account or device. Those consequences fall on the device owner who
  chooses to modify their device.

### 8.5 Security, abuse and third-party contact

- **Security vulnerabilities in this repository** (bridge, tooling, Wi-Fi root
  rollback/key handling, scripts): open a GitHub issue on this repository
  describing the affected file, scenario and suggested fix. **Do not include**
  tokens, Wi-Fi credentials, `didkey`, serial numbers, MAC addresses or raw
  private voice recordings. If GitHub private vulnerability reporting is enabled
  for the repository, you may use the **Security → Report a vulnerability** flow
  for sensitive reports.
- **Third-party abuse inquiries (preferred first point of contact):** if you are a
  rights holder, vendor or affected party with a concern about content in this
  repository (attribution, licensing, wording or scope of documentation), please
  **open a GitHub issue on this repository first** so maintainers can review and
  address it directly (fix attribution, adjust wording, remove material where
  justified) before filing a platform-wide abuse report. Please do not post
  private personal data in issues; link to public references where possible.
