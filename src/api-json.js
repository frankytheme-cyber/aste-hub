// Vite può restituire testo o HTML quando il proxy /api non raggiunge FastAPI.
// Non mostrare l'errore opaco di JSON.parse al posto della causa utile.
export async function readApiJson(response) {
  if (!response.ok) {
    throw new Error(`API non disponibile (HTTP ${response.status}). Verifica che il backend sia avviato con ./start.sh e che API_PORT coincida con quello di Vite.`);
  }

  const contentType = response.headers.get("content-type") || "";
  if (!contentType.toLowerCase().includes("application/json")) {
    throw new Error("Il server ha risposto con contenuto non JSON. Verifica che /api punti al backend FastAPI e che API_PORT coincida con quello di Vite.");
  }

  try {
    return await response.json();
  } catch {
    throw new Error("Il backend ha restituito JSON non valido. Controlla i log di ./start.sh.");
  }
}
