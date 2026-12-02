let loader: Promise<void> | null = null;

/** Loads the Maps JavaScript API once; `onAuthFailure` fires if Google rejects the key. */
export function loadGoogleMaps(key: string, onAuthFailure: () => void): Promise<void> {
  const callbacks = window as unknown as Record<string, () => void>;
  callbacks.gm_authFailure = onAuthFailure;
  loader ??= new Promise<void>((resolve, reject) => {
    callbacks.__equalGoogleMapsReady = () => resolve();
    const script = document.createElement('script');
    script.src = `https://maps.googleapis.com/maps/api/js?key=${encodeURIComponent(key)}&v=weekly&loading=async&callback=__equalGoogleMapsReady`;
    script.async = true;
    script.onerror = () => { loader = null; script.remove(); reject(new Error('Google Maps failed to load')); };
    document.head.append(script);
  });
  return loader;
}
