/**
 * Where the frontend looks for the API.
 *
 * Set `VITE_API_URL` at build time to the deployed backend origin, e.g.
 * `https://seraphs-api.onrender.com`. Vite inlines it into the bundle, so it
 * must be present in the build environment, not at runtime.
 *
 * With nothing set in production the requests go to the SAME ORIGIN, which is
 * a true statement about an unconfigured deployment. The previous default here
 * pointed at a hardcoded Railway hostname that nobody owns any more, so an
 * unconfigured build silently called a stranger's dead host and rendered the
 * fallback numbers as if they were data.
 */
const configured = import.meta.env.VITE_API_URL as string | undefined;

export const API_URL =
    configured ?? (import.meta.env.PROD ? '' : 'http://localhost:8000');

/** True when a production build has no backend configured. */
export const API_UNCONFIGURED = import.meta.env.PROD && !configured;

if (API_UNCONFIGURED) {
    console.warn(
        '[seraphs] VITE_API_URL is not set; API calls will resolve against this origin. ' +
        'Set it in the Vercel project environment and redeploy.',
    );
}
