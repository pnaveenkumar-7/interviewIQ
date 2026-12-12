# Security Policy

## Supported versions

Security fixes are applied to the latest release on the `main` branch. The
`v1.0-study` tag is a frozen version cited in an academic paper; it may not
receive fixes.

## Reporting a vulnerability

**Please do not report security vulnerabilities in a public GitHub issue.**

Use one of these private channels:

1. Use **GitHub private vulnerability reporting** for this repository: open the
   *Security* tab, choose *Report a vulnerability*, and submit a private
   **GitHub Security Advisory**
   (<https://github.com/pnaveenkumar-7/interviewIQ/security/advisories/new>;
   available once the repository is public and private reporting is enabled).
2. If advisories are not available, email the maintainer at
   **`<YOUR PROJECT EMAIL HERE>`**.

Include enough detail to reproduce the issue:

- affected version or commit,
- steps to reproduce,
- impact (for example, data exposure or privilege escalation),
- any suggested fix,
- whether you want to be credited.

Please allow a reasonable amount of time for a response before public
disclosure. We will acknowledge reports as soon as possible and coordinate a
fix and disclosure timeline.

## Scope

Examples of in-scope issues:

- authentication or session weaknesses,
- authorisation flaws that expose another student's or batch's data,
- injection, path traversal, or unsafe file upload handling,
- exposure of API keys, SMTP credentials, face templates, or transcripts,
- cross-site scripting in templates or user-controlled content.

Examples that are usually out of scope:

- missing security headers on the local development server,
- free-tier Gemini rate limits or model output quality,
- prototype face matching being spoofable (documented limitation),
- issues that require a compromised host or administrator account,
- social engineering.

## Handling secrets

- Never commit `.env`, databases, transcripts, recordings, or exports.
- Use your own Gemini and SMTP credentials; do not use institutional shared
  credentials for a public demo.
- If a key is exposed, rotate it with the provider immediately. Deleting the
  file is not enough if the key remains in Git history.
