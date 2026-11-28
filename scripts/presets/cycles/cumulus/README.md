# cumulus_les.bin

The cumulus of the BlenderViz Sky Texture are drawn from a large-eddy simulation of shallow
cumulus: four moments (about 24, 46, 74 and 96% cloud cover) of the cloud liquid water, resampled
to 25 m levels above each moment's cloud base and stored as 8 bits (square root of l / 2 g/kg).
Made with les_fetch.py and les_pack.py.

Data: Jakub, F. and Gregor, P. (2022): UCLA-LES shallow cumulus dataset with 3D cloud output
data. LMU Munich, Faculty of Physics. doi:10.57970/5d0k9-q2n86.
Licensed under Creative Commons Attribution 4.0 International (CC BY 4.0),
https://creativecommons.org/licenses/by/4.0/. Changes: four time steps of the liquid water
mixing ratio, resampled and quantised as above.
