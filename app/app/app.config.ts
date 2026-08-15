export default defineAppConfig({
  ui: {
    colors: {
      // `red` is mapped to the claw-red (#E5342B) scale in
      // `assets/css/main.css` via a `@theme static` override, so `primary`
      // resolves to the brand red rather than Tailwind's stock red.
      primary: 'red',
      neutral: 'stone'
    }
  }
})
