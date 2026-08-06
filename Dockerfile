# Apify's Python base image. Slim on purpose: this Actor talks HTTP with the standard library
# and needs no browser, which is what keeps compute cost (and therefore price) low.
FROM apify/actor-python:3.13

COPY requirements.txt ./
RUN echo "Python: $(python --version)" \
 && pip install --no-cache-dir -r requirements.txt \
 && pip freeze

COPY . ./

CMD ["python", "-m", "src"]
