# 📊 Resultats per a Muse — Fantasy Champion v3

Aquesta carpeta guarda automàticament els últims resums en Markdown generats per les GitHub Actions perquè el teu agent **Muse** pugui consultar-los directament des del repositori en qualsevol moment:

| Fitxer | Qui l'actualitza | Què conté |
| :--- | :--- | :--- |
| `resultats/ultim.md` | `muse_ask.yml` | L'última pregunta enviada per Muse (o pel mánager) i la resposta en viu del Director Deportivo. |
| `resultats/diari_ultim.md` | `daily_market_tracker.yml` | Resum del cicle matinal (`MORNING_FULL`): caixa inicial/projectada, onze òptim MILP, pujas, vendes i clàusules. |
| `resultats/sniper_ultim.md` | `pre_market_close_sniper.yml` | Resultat de l'últim tret de l'sniper de tancament de mercat (06:57 Madrid) jugador per jugador. |

## 💬 Com consultar en viu (Issue bústia)

1. Crea i fixa (Pin) un Issue al repositori amb:
   - **Títol:** `💬 Chat Muse — Fantasy Champion`
   - **Etiqueta (label):** `muse-chat`
2. Escriu qualsevol pregunta en llenguatge natural (o un comandament com `/estado`, `/once`, `/clausulas`, `/sniper`, `/resumen`) com a comentari en aquell Issue.
3. En ~20–35 segons, `muse_ask.yml` respondrà amb un nou comentari al mateix Issue i actualitzarà `resultats/ultim.md`.
