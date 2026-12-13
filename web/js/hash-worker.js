// Keep hashing and fallback SHA-256 off the UI thread; bound memory for all sizes.
const runtimeConfig = {webCryptoLimit: 0};
importScripts('/vendor/hash-wasm-sha256.umd.min.js', '/assets/js/upload.js');
self.onmessage = async ({data}) => {
    try {
        runtimeConfig.webCryptoLimit = Math.min(data.webCryptoLimit || 0, 32 * 1024 * 1024);
        const hash = await calculateFileHash(data.file, (processed, total) => {
            self.postMessage({processed, total});
        });
        self.postMessage({hash});
    } catch (error) { self.postMessage({error: error.message}); }
};
