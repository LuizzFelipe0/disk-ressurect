# Disk-Ressurect v0.3.0 — Windows

## What's new

- Bounded recovery continuation and clearer reporting of scan coverage and physical occurrences.
- NTFS metadata and extraction correctness improvements, including explicit rejection of unsupported data-stream flags.
- Bounded contiguous carving for the documented supported formats.
- Narrow, opt-in PNG reconstruction using complete cluster-aligned IDAT chunks.
- Removed the Open Raw Image interface while retaining backend raw-reader infrastructure.

## Recovery limits

The final Windows NTFS laboratory recovered three deleted originals by using surviving NTFS metadata and matched their independent SHA-256 values. That result is specific to the synthetic validation scenario; it does not establish application-level carving success or general image-fragment reconstruction. PNG reconstruction remains limited to its documented cluster-aligned IDAT strategy. Recovery depends on original bytes surviving and usable metadata being available. Overwritten content is not guaranteed recoverable.

Linux source and build infrastructure remain in the repository, but Linux runtime has not been verified and Linux packages are not included in this release.

## License

Disk-Ressurect is proprietary freeware. See `LICENSE` and `THIRD_PARTY_NOTICES`; third-party components remain subject to their applicable licenses.
