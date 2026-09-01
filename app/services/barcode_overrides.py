"""Canonical unique barcodes for variants that shared a code in the catalog export."""

# First owner of each colliding Excel barcode is left unchanged:
#   CRL1008_94795 (39 Siyah)  -> 13518211228460
#   FVR1002_15265 (39 Beyaz)  -> 13518211228890
#   TKT12-lacivert-40         -> 8691010684155
BARCODE_OVERRIDES: dict[str, str] = {
    "CRL1008_90021": "1351821190000",  # CRL1008 40 Siyah
    "CRL1008_57689": "1351821190001",  # CRL1008 41 Siyah
    "FVR1002_70134": "1351821190002",  # FVR1002 39 Siyah
    "SLX12-lacivert-44": "8691010996500",  # was wrongly TKT12's EAN
}
