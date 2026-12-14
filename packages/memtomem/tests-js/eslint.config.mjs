// ESLint for the web UI's static modules (`src/memtomem/web/static/*.js`).
//
// Run with `npm run lint` from this directory; CI runs it in the `test-js`
// job. The script `cd`s into the static directory and passes this file with
// `-c`, because ESLint ignores files outside the base path of the config,
// and the config lives here, next to the `node_modules` it imports from.
//
// The modules are classic `<script>` files loaded in order by `index.html`,
// so they share one global scope: a function declared in `app.js` is called
// from `context-gateway-*.js`, and ESLint, which lints one file at a time,
// cannot see that. That makes two recommended rules pure noise here, and the
// first ruleset keeps the rest of `recommended` with only these exceptions:
//
// - `no-undef` / `no-unused-vars`: cross-file globals (thousands of reports).
// - `no-empty` (catch only): `try { localStorage... } catch {}` is the
//   deliberate "storage unavailable" fallback throughout the UI.
// - `no-control-regex`: the CSV export matches \u0000-\u001f on purpose to
//   neutralize spreadsheet formula injection.
// - `no-useless-assignment`: three `let x = ''` defaults before an
//   if/else chain; a style nit, not a bug.
//
// Tighten these in follow-up PRs together with the code they would flag.
import js from '@eslint/js';
import globals from 'globals';

export default [
  {
    ignores: ['vendor/**'],
  },
  {
    files: ['*.js'],
    languageOptions: {
      ecmaVersion: 'latest',
      sourceType: 'script',
      globals: {
        ...globals.browser,
      },
    },
    linterOptions: {
      reportUnusedDisableDirectives: 'error',
    },
    rules: {
      ...js.configs.recommended.rules,
      'no-undef': 'off',
      'no-unused-vars': 'off',
      'no-empty': ['error', { allowEmptyCatch: true }],
      'no-control-regex': 'off',
      'no-useless-assignment': 'off',
    },
  },
];
