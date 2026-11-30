// Solves the Join page's proof-of-work puzzle (fedisport/domain/pow.py), off the page's
// thread: finds the number whose SHA-256 with the salt is the challenge.
self.onmessage = async (e) => {
  const { salt, challenge, maxnumber } = e.data;
  const enc = new TextEncoder();
  const hex = (buf) => Array.from(new Uint8Array(buf), (b) => b.toString(16).padStart(2, "0")).join("");
  for (let n = 0; n <= maxnumber; n++) {
    const digest = hex(await crypto.subtle.digest("SHA-256", enc.encode(salt + n)));
    if (digest === challenge) {
      self.postMessage({ number: n });
      return;
    }
    if (n % 5000 === 0) self.postMessage({ progress: n / maxnumber });
  }
  self.postMessage({ number: null });
};
