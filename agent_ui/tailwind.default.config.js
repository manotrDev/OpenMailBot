// Tailwind v3 config for login/ and accounts/. Those pages never had an inline
// tailwind.config, so they render with Tailwind's DEFAULT neutral/orange palette
// (not the warm remap index.html uses). Kept as-is so they look unchanged.
/** @type {import('tailwindcss').Config} */
module.exports = {
  content: ["./login/index.html", "./login/login.js", "./accounts/index.html", "./accounts/accounts.js", "./backend.js"],
  theme: { extend: {} },
  // login.js and accounts.js build classes from whole literal strings, which the
  // scanner sees. Nothing extra needed today.
  safelist: [],
};
