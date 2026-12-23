from time import sleep

import requests


def wikidata_query(query):
    for attempt in range(5):
        try:
            response = requests.post(
                'https://query.wikidata.org/sparql', data={'query': query},
                headers={'Accept': 'application/sparql-results+json', 'User-Agent': 'KinopubStats/1.0'},
                timeout=60,
            )
        except (requests.Timeout, requests.ConnectionError):
            if attempt == 4:
                raise
            sleep(30 * (attempt + 1))
            continue
        if response.status_code in (429, 502, 503, 504) and attempt < 4:
            retry = response.headers.get('Retry-After', '')
            sleep(min(180, max(int(retry) if retry.isdigit() else 30, 30 * (attempt + 1))))
            continue
        response.raise_for_status()
        return response.json()['results']['bindings']
