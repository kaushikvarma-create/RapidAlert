"""
Contract extractors: they READ the source of the product with the `ast` module and write
what they find to tests/golden/*.json. Nothing here imports `backend` (importing
backend.main builds the services and opens the camera streams), nothing is executed,
no network and no site file other than the calibrated keys of config/system.json is read.

    python3 -m tools.contract.write_goldens            # check: prints what differs, exit 1 on a difference
    python3 -m tools.contract.write_goldens --write    # write the golden files again, on purpose

A golden file may change only in a commit that carries the owner's sign-off.
"""
