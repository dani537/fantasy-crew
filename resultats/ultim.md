# 💬 Última Consulta — Muse ↔ Fantasy Champion

- **Fecha:** `2026-12-11 14:25:39 CET` · **Canal:** `workflow_dispatch` · **Autor:** `dani537`
- **Pregunta:** tienes una oferta, mira que haces con ella

---

Actualmente constan **4 ofertas recibidas esperando respuesta** (con 5/5 jugadores en el escaparate preventivo). El feed en vivo no detalla el jugador ni el importe exacto de cada una, pero el criterio del sistema en modo `FULL_AUTO` a **6.6 h del kickoff** (`21:00`) es el siguiente:

### 📊 Estado y Criterio Cuantitativo
* **Caja actual:** `3,451,998 €` (solvente; puja máxima `20,139,498 €`). El plan matinal de las `09:05` contemplaba **0 ventas**.
* **Candidatos prioritarios de venta (`NPV_SELL > NPV_HOLD`):**
  * **Rubén García** (`SPECULATIVE_FLIP`, rolls=0) — fuera del XI titular.
  * **Mandi** (`SPECULATIVE_FLIP`, rolls=7) — fuera del XI titular.
  * **Mario Soriano** — *matiz importante*: aunque es candidato por NPV, actualmente figura en el **XI óptimo 5-4-1 (53.8 xP)** aportando `2.9 xP`. Si no hay recambio garantizado en plantilla antes de las `21:00`, el optimizador ponderará no dejar cojo el once.
* **Intocables (`FRANCHISE_CORE`):** Berenguer, Bartra, Arda Güler y Fofana no se venden.

### ⚙️ Cómo proceder
Este canal es **únicamente de consulta** (no acepta ni rechaza ofertas en Biwenger). 
* Si quieres que el motor evalúe y ejecute la mejor decisión sobre esas 4 ofertas de inmediato, lanza manualmente **`tactical_pulse.yml`**.
* Si quieres bloquear o forzar alguna salida antes del pulso, deja una directiva con **`/intocable`**, **`/vetar`** o **`/nota`**.
