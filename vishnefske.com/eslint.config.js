'use strict';

// ESLint flat config for the Node services. CI runs it with
// --max-warnings=0, so everything the recommended set reports is a merge
// gate. Both services are CommonJS on Node 22 with zero npm dependencies,
// so there is nothing to resolve beyond the built-ins and the globals that
// the `globals` package already describes.

const js = require('@eslint/js');
const globals = require('globals');

module.exports = [
  {
    // Built artefacts (see .prettierignore for why) and the tool install.
    ignores: ['www/**', 'node_modules/**'],
  },
  js.configs.recommended,
  {
    files: ['**/*.js'],
    languageOptions: {
      ecmaVersion: 2024,
      sourceType: 'commonjs',
      globals: globals.node,
    },
  },
];
