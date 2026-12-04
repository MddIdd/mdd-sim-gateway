# AOSP Carrier ID data

`carrier_list.textpb` is copied from Android Open Source Project's
`platform/packages/providers/TelephonyProvider` repository and is licensed under
Apache-2.0. It is used offline to identify a SIM's home network and, when SPN/GID/IMSI
rules match, its specific MVNO brand.

Vendored revision: `bca387f553a4493c88e24455172225fd1049c91f`

Refresh deliberately, after reviewing the upstream diff:

```bash
python3 tools/update_aosp_carrier_data.py <full-reviewed-commit>
```

# Verified carrier profiles (`engine/carrier_profiles.json`)

`engine/carrier_profiles.json` is the single declarative table of empirically
verified per-carrier VoWiFi/IMS defaults (non-standard ePDG hostname, preferred
SWu CP address family, IDr mode, PANI country, IMS access type, and SIP URI
parameters), keyed by canonical `MCC3-MNC3` (for example `454-003` for 3 Hong
Kong). Both Control and Engine images ship this same file. Explicit per-line
settings always override these defaults. Only add entries verified against a
live line.
