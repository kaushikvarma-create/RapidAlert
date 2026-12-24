"""Site locations: the list of official locations and which camera looks at which one.

The package stands alone, like backend/scanner: its files import nothing from the rest of the
backend, and importing it does no work of its own.

  sheet.py    reads an uploaded Excel or CSV file
  template.py makes the model Excel file people fill in
  match.py    finds the location of a camera from the two names
  store.py    the locations and the camera assignments, in a database file of their own
  router.py   the web routes under /api/locations
"""
