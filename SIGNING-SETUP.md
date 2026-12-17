# SignPath setup (one-time) — راهنمای راه‌اندازی امضای دیجیتال

The workflow works without any of this (installer stays unsigned). Do these steps to turn signing on.

## 1. Prerequisites
1. Repository is **public** and has an OSI license (`LICENSE` = MIT is included; change it if you want another).
2. MFA is enabled on your GitHub account (Settings → Password and authentication).
3. README contains the "Code signing policy" section (already added).
4. Push everything and make sure the "Build Windows installer" run is green.

## 2. Apply
Go to https://signpath.org → Apply, and submit the repository URL. Wait for approval (can take days).

## 3. After approval, in the SignPath web portal
1. Create/open the project, slug: `DeepCommit` (or any slug; set the variable below if different).
2. Add a **signing policy** with slug `release-signing`, with **manual approval** required.
3. Add the **artifact configuration**: paste the content of `.signpath/artifact-configuration.xml` (set it as default).
4. Install the **SignPath GitHub App** on your repository (needed for origin verification).
5. Create a **CI user** + API token. Give it Submitter on the policy and Reader on the project.
6. Copy your **Organization ID** (GUID).

## 4. In GitHub: Settings → Secrets and variables → Actions
- Secret: `SIGNPATH_API_TOKEN`
- Variable: `SIGNPATH_ORGANIZATION_ID`
- Variables (only if your slugs differ): `SIGNPATH_PROJECT_SLUG`, `SIGNPATH_SIGNING_POLICY_SLUG`

## 5. Release
```
git tag v2.4.1
git push origin v2.4.1
```
The workflow builds, submits the request to SignPath, and waits up to 1 hour. Approve the request in the SignPath dashboard.
The signed installer plus its `.sha256` file are attached to the GitHub Release.

Note: the publisher shown by Windows will be "SignPath Foundation". SmartScreen reputation may still take a while to build.
Check https://github.com/SignPath/github-action-submit-signing-request for the latest action version.
