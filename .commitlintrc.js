module.exports = {
  parserPreset: "conventional-changelog-conventionalcommits",
  // Dependabot sometimes writes "Chore(deps)", and its commits can't be renamed once merged.
  ignores: [
    (message) =>
      message.includes("Signed-off-by: dependabot[bot] <support@github.com>"),
  ],
  rules: {
    "subject-empty": [2, "never"],
    "type-case": [2, "always", "lower-case"],
    "type-empty": [2, "never"],
    "type-enum": [
      2,
      "always",
      [
        "build",
        "chore",
        "ci",
        "docs",
        "feat",
        "fix",
        "perf",
        "refactor",
        "revert",
        "style",
        "test",
      ],
    ],
  },
};
