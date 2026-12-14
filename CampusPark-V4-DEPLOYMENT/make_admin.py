import sqlite3, sys

if len(sys.argv) != 2:
    print("Usage: python make_admin.py your@email.com")
    sys.exit(1)

email = sys.argv[1].strip()
con = sqlite3.connect("campuspark.db")
cur = con.execute("UPDATE users SET role='admin' WHERE lower(email)=lower(?)", (email,))
con.commit()
if cur.rowcount:
    print(f"Done: {email} is now an admin. Start the server and sign in at /admin.")
else:
    print(f"No account found for {email}. Register it in the portal first.")
    print("Existing accounts:", [r[0] for r in con.execute("SELECT email FROM users")])
con.close()