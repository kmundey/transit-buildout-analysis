## `build_clean_aaa_data.py`

Outputs:
- `job_access_tract_panel.csv`: this is the main input for the Q1 regression and the event-study plots
- `job_access_block_wide.csv`: the block-level values behind the tract panel. The Q1 notebook uses blocks for the distance-band robustness check. It's needed to rebuild the tract panel any other way.
- `tracts_fairfax_2010.gpkg`: the tract shapes for mapping and for assigning treatment/control groups.
- `job_access_block_diagnostics.csv`: summary of the cleaned data by year (2014-2019, 2021): blocks_in_file, share_of_2014_blocks_found, no_data_in_file, zero_jobs, positive_jobs
- `job_access_balanced_summary.csv`: 
- `job_access_file_metadata.csv`: 