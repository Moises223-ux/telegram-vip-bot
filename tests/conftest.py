# Os testes deste projeto usam unittest e são executados de dentro de
# telegram-video-bot. Evita que o pytest da raiz do FreeLLM tente coletá-los.
collect_ignore_glob = ["test_*.py"]
