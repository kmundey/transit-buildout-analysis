# 2019 Accessibility Data

This describes the accessibility data archives for the year 2019, produced as part of the National Accessibility Evaluation project.

## File Format

The data are stored in Geopackages, with the file extension .gpkg. Geopackages can be added as a normal data source in ArcGIS and QGIS.

The specific data contents of each file are indicated by the filenames, which are described below.

## Data Files

Data files have names following the format:

[area]_[mode]_[year]_[ltsrank]_[departure time].gpkg

	- area: indicates the geographic area covered by this dataset
	- mode: two-letter code indicating the transport mode used in this dataset ("bi" is bike, "tr" is transit, "wa" is walk, and "au" is auto)
	- year: indicates the year for which this dataset is relevant
	- ltsrank: indicates the maximal Level of Traffic Stress (LTS) rank tolerance (1, 2, 3, or 4) used for this dataset (bike only; other modes do not have this variable code in the filenames)
	- departure time: indicates the departure time used for the accessibility data in this dataset (in 24-hour format)

For example, the file...

	CA_bi_2019_30_lts2_1200-1200.gpkg

...contains bike access data covering the state of California, for 2019, for a travel time threshold of 30 minutes, and using a max LTS score of 2. All bike and walk access datasets use the same departure time of 12 PM noon.

## Opening and Using Geopackages in ArcGIS

1) Unzip the zip archive
2) Use the "Add Data" function in Arc to select the .gpkg file
3) Select which layer(s) are needed -- always select "main.blocks" as this layer contains the Census block shapes; select any other attribute data layers as well

There are two types of layers in the geopackage file -- the "main.blocks" layer is the spatial features layer, and all other layers are numerical attribute data tables. The numerical attribute layers are named with the following format:

[mode]_[threshold]_minutes
	
	- mode: two-letter code indicating the transport mode used
	- threshold: travel time threshold used for this data layer

To use the data spatially, perform a join between the "main.blocks" layer and the desired numerical data layer, using the numerical "id" fields as join fields.

The numerical data layers contain two years of LEHD data. Data fields corresponding to the year 2017 are appended with "_17" and data fields corresponding to the year 2016 are appended with "_16." Full variable descriptions for all data fields are listed in the "fieldname_descriptions" data layer.