export default [{
  files: ["guanwei/interfaces/**/*.js"],
  languageOptions: {
    sourceType: "script",
    globals: { document: "readonly", fetch: "readonly", EventSource: "readonly" }
  },
  rules: {
    "no-undef": "error", "no-unused-vars": "error", "no-unreachable": "error",
    "no-dupe-keys": "error", "no-const-assign": "error", "eqeqeq": "error"
  }
}];
