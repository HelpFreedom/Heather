async function readResearchFile(expected, address, credentialed, limit) {
  const current = new URL(location.href);
  current.hash = "";
  const target = new URL(address);
  if (current.href !== expected || current.origin !== target.origin ||
      !["https:", "http:", "blob:"].includes(target.protocol)) return {error: "unsafe_target"};
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), 40_000);
  const pieces = [];
  let size = 0;
  try {
    const page = window;
    const response = await page.fetch(target.href, {method: "GET", mode: "same-origin",
      credentials: credentialed ? "same-origin" : "omit", redirect: "error", referrerPolicy: "no-referrer",
      cache: "no-store", signal: controller.signal});
    if (!response.ok) return response.status >= 400 ? {httpStatus: response.status} : {error: "network_error"};
    if (!response.body) return {error: "size"};
    if (/text\/html|application\/xhtml\+xml/i.test(response.headers.get("content-type") || "")) {
      controller.abort();
      return {error: "html_instead_of_document"};
    }
    if (Number(response.headers.get("content-length")) > limit) {
      controller.abort();
      return {error: "size"};
    }
    const reader = response.body.getReader();
    while (true) {
      const {done, value} = await reader.read();
      if (done) break;
      size += value.byteLength;
      if (size > limit) { controller.abort(); return {error: "size"}; }
      pieces.push(value);
    }
    if (!size) return {error: "size"};
    const bytes = new Uint8Array(size);
    let offset = 0;
    for (const piece of pieces) { bytes.set(piece, offset); offset += piece.length; }
    let encoded = "";
    for (let start = 0; start < bytes.length; start += 24576)
      encoded += btoa(String.fromCharCode(...bytes.subarray(start, start + 24576)));
    return {encoded};
  } catch {
    return {error: controller.signal.aborted ? "timeout" : "network_error"};
  } finally {
    clearTimeout(timer);
  }
}
