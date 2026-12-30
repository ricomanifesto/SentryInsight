export default [
  {
    files: [
      "backend/report-control-plane/src/**/*.js",
      "scripts/*.mjs",
      "site/*.js",
      "playwright*.js",
      "tests/**/*.js",
    ],
    rules: {
      "no-unused-vars": ["error", { args: "after-used", caughtErrors: "none" }],
      camelcase: ["error", { properties: "never" }],
      complexity: ["error", 25],
    },
  },
  // A report heading such as "7-Zip ..." has an ID that starts with a digit,
  // which "#id" cannot select. tests/browser runs on every new report.
  {
    files: ["tests/**/*.js"],
    rules: {
      "no-restricted-syntax": [
        "error",
        {
          selector:
            "CallExpression[callee.property.name='locator'] > TemplateLiteral > TemplateElement[value.raw=/(^|\\s)\\w*#$/]",
          message:
            'Select a computed ID with [id="..."]; "#" fails when the ID starts with a digit.',
        },
      ],
    },
  },
  // Bound the existing dispatch and validation trees at their current maxima.
  {
    files: ["backend/report-control-plane/src/completion.js"],
    rules: { complexity: ["error", 27] },
  },
  {
    files: ["backend/report-control-plane/src/projection.js"],
    rules: { complexity: ["error", 40] },
  },
  {
    files: ["backend/report-control-plane/src/**/*.js", "site/*.js"],
    rules: {
      "no-restricted-imports": [
        "error",
        {
          patterns: [
            {
              group: ["node:*", "**/tests/**", "**/local/**"],
              message: "Keep browser and Worker modules independent of Node and test harnesses.",
            },
          ],
        },
      ],
    },
  },
];
