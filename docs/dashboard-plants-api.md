# סיכום העציצים לטאבלט — `GET /api/dashboard/plants`

קריאה בלבד, מוגנת במפתח. שום דבר לא נכתב למסד.

## חוזה
- בקשה: `GET /api/dashboard/plants?today=YYYY-MM-DD`, כותרת `X-Dashboard-Key`.
- 200: `{"ok": true, "today": "...", "plants": [{id, name, room, status, last_watered, days_since, interval_days}]}`
- `status`: `overdue` / `due` / `checked` / `ok` / `auto` — כמו בדף העציצים.
- 400 `today` שגוי או רחוק ביותר מיום · 401 מפתח חסר/שגוי · 429 חמישה כשלים בעשר דקות (`Retry-After`) · 503 `DASHBOARD_API_KEY` לא מוגדר · 500 שגיאת שרת.

## הגדרה
1. יצירת מפתח: `python -c "import secrets; print(secrets.token_urlsafe(32))"`
2. ב-Vercel: Settings → Environment Variables → `DASHBOARD_API_KEY`, לסביבה שהטאבלט פונה אליה (Production ו/או Preview), ואז Redeploy.
3. בטאבלט: ⚙ → Plants (dashboard site) → כתובת האתר והמפתח → Save & test.

את המפתח לא שומרים בריפו (הוא ציבורי).

## הנחיה לצד הטאבלט (להעתקה)

```text
HomeDashboard, plants card: change when the plant summary is fetched.
- Fetch three times a day, device local time: 00:00, 08:00, 14:00. Drop the 5-minute polling.
- If a slot was missed (tablet asleep, app closed, request failed), fetch on wake/open, and retry a failed fetch
  after a few minutes (not in a tight loop: 5 bad keys in 10 minutes are locked for 5 minutes).
- Always send ?today=<device local date>.
- Add a refresh button in the plants card menu that fetches immediately; show the time of the last successful
  update, disable the button while loading, and keep the old data if the fetch fails.
- The 00:00 fetch already counts that day's automatic waterings; no extra fetch per watering time is needed.
- Handle 429 (wait for Retry-After) and 400 (device date is off).
- For status "auto" do not show "every N days" (interval_days is not the irrigation plan's schedule).
  When last_watered is null, days_since counts from the day the plant was added: do not show "watered N days ago".
```
