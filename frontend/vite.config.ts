import { sveltekit } from '@sveltejs/kit/vite';
import { defineConfig } from 'vite';

// Large libraries only some pages need, each in its own long-cached file.
const vendors: Record<string, string> = {
  three: 'three',
  'livekit-client': 'livekit',
  'maplibre-gl': 'maplibre',
  '@mediapipe/tasks-vision': 'mediapipe'
};

/** A function, not a name map: SvelteKit reuses this config for its server build, where these
    packages are external and a map would fail. Scripts only: a page that imports just a
    stylesheet or a `?url` must not pull in the library with it. */
function manualChunks(id: string) {
  if (!/\.m?js$/.test(id)) return;
  const name = id.split('/node_modules/').at(-1)?.match(/^(?:@[^/]+\/)?[^/]+/)?.[0];
  return name && Object.hasOwn(vendors, name) ? `vendor-${vendors[name]}` : undefined;
}

export default defineConfig({
  plugins: [sveltekit()],
  build: {
    // MapLibre ships as one 1 MB module that cannot be split further.
    chunkSizeWarningLimit: 1100,
    rollupOptions: { output: { manualChunks } }
  }
});
