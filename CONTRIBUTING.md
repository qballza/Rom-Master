# Contributing

Ideas, bug reports and pull requests are welcome.

## Report a problem or suggest a feature

[Open an issue](https://github.com/qballza/Rom-Master/issues/new). Include your
operating system, Python version, what you did, what you expected and the error
shown. Remove passwords and personal paths from anything you paste.

## Submit a change

1. Fork the repository and create a branch from `main`.
2. Make a focused change. The app deliberately has no third-party dependencies.
3. Run the tests, and add one for new behaviour:

   ```shell
   python -m unittest discover -s tests
   ```

4. Open a pull request describing what changed and why.

Tests must not contact real websites.

## What not to include

- ROMs, BIOS files, or copyrighted artwork
- Links to infringing content, in code, documentation, issues or pull requests
- Credentials, cookies, API keys, or your `data` folder
- Ways to bypass logins, captchas, rate limits or other access controls

## Versions

Versions follow [Semantic Versioning](https://semver.org/). Notable changes go
in [CHANGELOG.md](CHANGELOG.md) under **Unreleased**. Releases are tagged
`vMAJOR.MINOR.PATCH`.
