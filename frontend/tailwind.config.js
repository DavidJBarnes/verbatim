/** @type {import('tailwindcss').Config} */
export default {
  content: ['./index.html', './src/**/*.{ts,tsx}'],
  theme: {
    extend: {
      keyframes: {
        pulseHi: {
          '0%': { backgroundColor: 'rgba(250, 204, 21, 0.6)' },
          '100%': { backgroundColor: 'rgba(250, 204, 21, 0)' },
        },
      },
      animation: {
        pulseHi: 'pulseHi 1.2s ease-out',
      },
    },
  },
  plugins: [],
};
