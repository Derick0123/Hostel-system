IDEAL PLATINUM HOSTEL - HOSTEL MANAGEMENT SYSTEM (Python / Flask / SQLite)
==========================================================================
Built from the proposal "Design and Implementation of an Offline and Online
Hostel Management System for Ideal Platinum Hostel, Nakawa" (FR1-FR15).

HOW TO RUN (Windows)
 1. Install Python 3.9+ from python.org (tick "Add Python to PATH").
 2. Unzip this folder. Double-click run.bat (needs internet ONCE to install Flask).
 3. Browser opens at http://127.0.0.1:5000
 Manual: open a terminal in this folder:
     pip install -r requirements.txt
     python app.py
 Mac/Linux: ./run.sh

DEMO LOGINS (change after first login: top-right "Change password")
   admin   / admin123     Administrator - everything
   warden  / warden123    Warden  - residents, rooms, allocation, visitors, maintenance, notices
   cashier / cashier123   Cashier - payments, receipts, finance reports
   Demo residents: username = registration number shown on the Residents page (e.g. IPH/2026/0001),
   password resident123. New residents get a random password shown once at registration
   (or use "Reset portal password" on their page).

SCREENS
 Public:  Resident portal (rooms & availability, notices), Book a bed request, Login
 Resident: My room, balance, payments/receipts, report a problem/complaint
 Staff:   Dashboard, Residents (search/register/edit/vacate), Rooms & beds,
          Allocation (allocate/transfer/release), Booking requests (approve/reject),
          Record payment, Payments & receipts (printable), Visitors, Maintenance & complaints,
          Notices, Reports (occupancy, allocation, payments, arrears; CSV + print)
 Admin:   Users & roles, Audit log, Synchronization, Backup & restore, Settings

RULES ENFORCED
 - A bed cannot be double-allocated (database unique index + checks); gender rules; beds under maintenance blocked
 - Duplicate-resident warning; mandatory field/phone validation
 - Mobile money / bank payments require a transaction reference; duplicate references rejected
 - Part-payments allowed; status Paid / Partly paid / Outstanding; numbered receipts RCP-YYYY-00001
 - Every insert/update/delete is written to the audit log and sync queue
 - Passwords hashed; CSRF tokens on all forms; role-based access

OFFLINE / ONLINE
 Works fully offline on one PC (data/hostel.db). "Synchronization" pushes queued changes to
 data/online_replica.db to simulate the online server. To go truly online you would host the
 app on a server and replace the sync step with a real HTTPS call - not included in this test build.

DATA
 Demo data is loaded on first run. To start clean: close the app, delete the data folder
 contents (hostel.db) and start again, then delete demo rooms/users as needed,
 or edit seed_demo() in db.py before first run to remove the sample data.
 Backups are saved in the backups folder. Set HOSTEL_SECRET env var for a private session key.
