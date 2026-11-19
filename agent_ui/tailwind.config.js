// Tailwind v3 config for index.html (warm palette). Carried over from the
// inline tailwind.config that used to live in index.html.
/** @type {import('tailwindcss').Config} */
module.exports = {
  content: ["./index.html", "./app.js", "./backend.js"],
  theme: {
    extend: {
      colors: {
        neutral: {
          50: '#faf9f5', 100: '#f0eee6', 200: '#e4e1d7', 300: '#d1cdc0',
          400: '#aaa599', 500: '#857f72', 600: '#68635a', 700: '#4f4b44',
          800: '#35322d', 900: '#262624', 950: '#1b1a18',
        },
        orange: {
          50: '#fdf4f0', 100: '#faeae0', 200: '#f3d3bf', 300: '#e9b595',
          400: '#e0976d', 500: '#da7756', 600: '#c2603f', 700: '#a14d33',
          800: '#823f2b', 900: '#693425', 950: '#381a11',
        },
      },
    },
  },
  // Classes the scanner cannot see. Every class in app.js is currently a
  // literal string, so nothing is needed today; add dynamically built names here.
  safelist: [],
};
