// A deliberately narrow lint: it only catches identifiers that do not exist at runtime.
// A JSX build does not check them, so a reference to a removed variable ships and blanks
// the whole console on first render (v1.14.4). Style rules are intentionally absent.
import globals from 'globals'
import react from 'eslint-plugin-react'
import reactHooks from 'eslint-plugin-react-hooks'

export default [
  {
    files: ['src/**/*.{js,jsx}'],
    plugins: { react, 'react-hooks': reactHooks },
    languageOptions: {
      ecmaVersion: 2022,
      sourceType: 'module',
      parserOptions: { ecmaFeatures: { jsx: true } },
      globals: { ...globals.browser },
    },
    // The source carries react-hooks disable comments; the plugin is loaded only so they
    // resolve, and its rules stay off.
    linterOptions: { reportUnusedDisableDirectives: 'off' },
    settings: { react: { version: 'detect' } },
    rules: {
      'no-undef': 'error',
      'react/jsx-no-undef': 'error',
      'react/jsx-uses-vars': 'error',
      'react/jsx-uses-react': 'error',
      'react-hooks/exhaustive-deps': 'off',
    },
  },
]
