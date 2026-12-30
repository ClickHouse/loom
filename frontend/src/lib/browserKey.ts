// IndexedDB can keep a non-exportable CryptoKey across reloads. Its version-change
// transaction serializes the first key creation across tabs.
export async function browserKey(): Promise<CryptoKey> {
  const first = await crypto.subtle.generateKey({ name: "AES-GCM", length: 256 }, false, ["encrypt", "decrypt"]);
  return new Promise((resolve, reject) => {
    const open = indexedDB.open("loom_dashboard", 1);
    open.onupgradeneeded = () => open.result.createObjectStore("keys").add(first, "session");
    open.onblocked = () => reject(new Error("Session key storage is blocked"));
    open.onerror = () => reject(open.error);
    open.onsuccess = () => {
      const db = open.result;
      if (!db.objectStoreNames.contains("keys")) {
        db.close();
        reject(new Error("Session key storage is unavailable"));
        return;
      }
      const read = db.transaction("keys").objectStore("keys").get("session");
      read.onerror = () => reject(read.error);
      read.onsuccess = () => resolve(read.result);
      db.close();
    };
  });
}
