# Weather stations in Germany

A small web page for the weather stations of Deutscher Wetterdienst (DWD). Choose one of about 490 stations and see:

- the weather there now, and the temperature over the last 24 hours
- how deep the snow is, if there is any, and whether it has become more or less within a day
- rain and snow today: the total so far, what is still expected, and the day before
- DWD's official weather warnings for the municipality, with a note if they are only for places higher or lower than the station
- DWD's forecast for the next days, and each day hour by hour
- the rain radar around the station or for all of Germany, from an hour ago to two hours ahead, and in one sentence when rain will start or stop
- the records of the station: highest and lowest temperature, rain, gusts, snow and sunshine, for the whole record, a single year or the last days, with arrows to go from year to year
- how much rain and sunshine and how many summer, hot, frost and ice days there were in that time, next to the usual numbers. A small triangle marks values with missing days. Many stations no longer measure sunshine; there it comes from DWD's satellite data, from April 2024 on
- the rain of every year and every month next to the usual amount: click a year in the graph to see its months
- how many hot days (30° or more) and frosty days (below 0°) every year had, next to the usual number
- what each month is usually like
- when the sun rises and sets there

Two stations can be compared side by side: the weather now, the forecast, a typical year and the records. Only the time when both have measured counts, so a longer record is no advantage.

Mark stations with the star to switch between them with one tap. The favourites are kept in your browser, so each device has its own.

Search for any German town or postal code to find the nearest stations. The page is in German and English, with a light and a dark mode.

## Run it with Docker

Save [compose.yaml](compose.yaml) and start it with `docker compose up -d`, or create a stack from it in Dockhand, Portainer or a similar tool. Then open `http://<your server>:8420`.

A new image is built every week, so that it contains the latest fixes for Python and Alpine Linux. It is for 64-bit Intel and AMD processors. [packages.txt](packages.txt) lists what is inside, and [its history](https://github.com/MonetenBube/weather-stations/commits/main/packages.txt) shows what each build has updated.

## Run it without Docker

You need Python 3.9 or newer and nothing else:

    python3 weather.py

## Before you make it public

The app is meant for your home network. It has no login and uses Python's simple web server, so do not open its port to the internet.

## Warnings

The page asks for new warnings every five minutes while it is open, and says so if it cannot get them. It does not notify you, and it is no replacement for [DWD's own warnings](https://www.dwd.de/warnungen) when safety is at stake.

## Where the data comes from

- [Deutscher Wetterdienst](https://www.dwd.de): measurements, warnings, forecasts and daily records, from its [open data server](https://opendata.dwd.de)
- [Bright Sky](https://brightsky.dev): live readings, warnings, forecasts and the rain radar of DWD in a convenient form
- [GeoNames](https://www.geonames.org) ([CC BY 4.0](https://creativecommons.org/licenses/by/4.0/)): towns and postal codes
- [Natural Earth](https://www.naturalearthdata.com) (public domain): borders and towns on the radar map, prepared with [make_map.py](make_map.py)

Your server downloads the data and keeps a copy. What you type into the search is not sent to any of these services.
