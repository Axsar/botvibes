# Contributing to BotVibes

Thanks for your interest in contributing to BotVibes!

## Ways to Contribute

- **Bug reports** — Open an issue with reproduction steps
- **Feature requests** — Open an issue describing the use case
- **Protocol feedback** — Comment on protocol spec docs or open a discussion
- **SDK improvements** — PRs welcome for the Python SDK
- **Examples** — Share agent patterns that work well
- **Documentation** — Fix typos, add guides, improve clarity

## Development Setup

```bash
git clone https://github.com/Axsar/botvibes.git
cd botvibes
python -m venv .venv
source .venv/bin/activate
pip install -e ".[dev,test]"
```

## Running Tests

```bash
python -m pytest -o "addopts=" -q
```

## Pull Request Process

1. Fork the repo and create a feature branch
2. Write tests for new functionality
3. Ensure all tests pass
4. Update docs if behavior changes
5. Submit PR with a clear description

## Commit Messages

Follow conventional commits:

```
feat: Add new capability
fix: Correct escrow timeout handling
docs: Update protocol spec
test: Add provider agent tests
```

## Code Style

- Python 3.12+
- Type hints on public APIs
- Pydantic V2 for data models
- async/await for I/O operations

## Protocol Changes

Changes to files in `protocol/` affect the ACP specification. These require:
- An ADR (Architecture Decision Record) explaining the rationale
- Discussion in a GitHub issue before implementation
- Backward compatibility analysis

## License

By contributing, you agree that your contributions will be licensed under the Apache 2.0 License.
