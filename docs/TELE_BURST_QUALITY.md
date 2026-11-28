# Qualidade da fusão RAW tele no Galaxy S24

## Protocolo

O avaliador [evaluate_tele_burst.py](../tools/calibration/evaluate_tele_burst.py) lê o manifesto e verifica os hashes e a procedência dos pares pelo importador Bayer, incluindo a ordem dos frames, a lente física 6, o crop, a exposição e a geometria. Para cada captura, os prefixos cronológicos de 1, 2, 3 e 4 quadros partem da mesma âncora de índice 0. Compara-se cada prefixo de 2 a 4 quadros com e sem o veto local de movimento. Todos os demais pesos e a proteção de saturação permanecem ativos. A translação é estimada pelo algoritmo existente e o avaliador exige os mesmos hashes, decisões, translações e confiança para cada quadro repetido, dentro de 0,000001 fotossítio.

Todos os mosaicos passam pelo mesmo GainMap, demosaico Malvar–He–Cutler, matriz de cor e orientação da âncora. As execuções abaixo usam 0 EV e o mesmo recorte de 3648 × 2736, com conversão sRGB, sem curva adicional. O JPEG Samsung é o par Camera2 do primeiro frame. Estima-se uma transformação de similaridade única, no grid de 1280 × 960, validada com correspondências que ficaram fora do ajuste. As pranchas usam recortes de pixels nativos RAW. Só o JPEG é reamostrado para o mesmo enquadramento dos recortes e o RAW reservado é reamostrado por fase Bayer. As pranchas também permitem examinar diferenças de exposição e tratamento do fabricante.

Com cinco DNGs, o quinto fica reservado para todos os prefixos. Com quatro DNGs, o quarto fica reservado para os prefixos 1–3 e é usado na fusão de quatro. O erro com o RAW reservado usa as mesmas regiões válidas em cada comparação. Esse RAW contém ruído próprio, amostragem bilinear e possíveis mudanças da cena. O erro mede concordância dentro da rajada e a interpolação pode favorecer imagens suavizadas. As capturas reais não têm uma imagem limpa independente. O ensaio de oclusão sintético tem trajetória e alvo conhecidos.

As métricas incluem:

- Ruído aparente medido por MAD escalado da alta frequência da luma em 24 blocos planos de 96 × 96 selecionados na âncora, e por fase antes do GainMap no Bayer. O percentil de bootstrap espacial pareado de 95% descreve a variação entre blocos da cena. A medida inclui resíduo de textura e não abrange variação entre disparos.
- Bordas medidas pela projeção do gradiente suavizado da saída sobre as arestas selecionadas no guia. Textura medida pela energia robusta de uma banda espacial, que inclui grão, e por projeção da banda no guia. Um guia de uma só exposição também carrega ruído. Os recortes permitem avaliar contorno, legibilidade e textura junto às métricas.
- Cor medida por ΔE76 em RGB convertido para Lab após suavização, com referência à âncora nos azulejos coloridos e ao JPEG no grid comum. O ΔE contra o JPEG incorpora diferenças de tom e exposição.
- Realces medidos pela contagem de fotossítios da âncora em ou acima de 0,98, alterações exatas nesses fotossítios, RMS em [0,90, 0,98) e clipping RGB linear.
- Suporte medido pela contagem efetiva de Kish, cobertura com pelo menos 1,05 quadros efetivos, veto duro e confiança média por auxiliar. O σ condicional corresponde ao modelo de ruído e não incorpora todo o erro estrutural da interpolação ou de movimento.
- Tempo de leitura, registro e fusão pelo relógio monotônico do host e tempo de revelação RAW medido à parte. Os valores não incluem latência do Galaxy, JPEG ou MediaStore. A linha da âncora inclui a preparação de variância da rotina de fusão para comparar as rotas.

## Reprodução

Em PowerShell, na raiz do repositório, com Python 3.12 e [dependências fixadas do laboratório](../tools/calibration/requirements-tele-raw.txt):

```powershell
$lab = '../s24-qa/evolution-20261128'
$python = '../s24-qa/offdevice-lab/burst/venv/Scripts/python.exe'
& $python -m unittest discover -s tools/calibration -p 'test_evaluate_tele_burst.py' -v
$static4 = "$lab/bursts/burst-07d07cca-deeb-4139-bc71-a600c4614152/manifest.json"
$static5 = "$lab/bursts/burst-ceb62f4c-adcc-4def-bc60-81cacb377167/manifest.json"
$nov26 = '../s24-qa/photo-performance-20261126/field-raw-bursts/burst-43b2bd85-807d-4a6f-8899-984868aed18b/manifest.json'
$evidence = "$lab/tele-burst-quality"
& $python tools/calibration/evaluate_tele_burst.py $nov26 --rois "$evidence/nov26-rois.json" --timing-repeats 3 --out "$evidence/nov26-replay"
& $python tools/calibration/evaluate_tele_burst.py $static4 --rois "$evidence/nov28-rois.json" --out "$evidence/nov28-static-4-replay"
& $python tools/calibration/evaluate_tele_burst.py $static5 --rois "$evidence/nov28-rois.json" --timing-repeats 3 --out "$evidence/nov28-static-5-replay"
```

Os manifestos, pranchas e relatórios JSON ficam no diretório privado de evidências. Os hashes SHA-256 de cada DNG e JPEG, timestamps, coordenadas dos blocos, tempos individuais, matriz de cor e métricas por região estão em cada `quality-report.json`. A opção `--rois` recebe uma lista JSON com os campos `name`, `kind` e `xywh`. As coordenadas são x, y, largura e altura em pixels do mosaico Bayer sem rotação.

| Região | Tipo | ROI em 26/11 | ROI nas estáticas de 28/11 |
| --- | --- | --- | --- |
| `wall` | `flat` | [2992, 830, 304, 256] | [2952, 870, 304, 256] |
| `printed-text` | `edge` | [1552, 1040, 352, 240] | [1664, 932, 352, 240] |
| `figure-detail` | `texture` | [2032, 1272, 336, 232] | [2112, 1112, 336, 232] |
| `color-tiles` | `color` | [188, 1988, 360, 330] | [304, 1940, 360, 330] |
| `specular` | `highlight` | [2112, 1120, 224, 160] | [2100, 1040, 340, 176] |

## Resultados estáticos de 26 e 28/11

Três sequências da mesma natureza-morta, em dois níveis de iluminação, no SM-S9210 com firmware S9210ZHU6EZJD, rota 0/6, focal de 7 mm e enquadramento nominal 3×. As exposições ficaram fixas em cada sequência. A captura de 26/11 usou ISO 652, 29,99 ms e 99,97 ms entre o primeiro e o último RAW. A primeira de 28/11 usou ISO 153, 19,98 ms e 99,97 ms de intervalo total. A sequência de cinco de 28/11 usou ISO 148 e 19,98 ms.

| Captura e variante | MAD luma em planos, 0–255 | Projeção de gradiente no texto vs. âncora | MAD da banda de textura, 0–255 | Quadros efetivos p50 | RMSE Bayer vs. reservado |
| --- | ---: | ---: | ---: | ---: | ---: |
| 26/11, âncora | 5,457 | 1,000 | 3,575 | 1,00 | 0,01382 |
| 26/11, 2 com veto | 3,936 | 0,938 | 2,911 | 1,92 | 0,01152 |
| 26/11, 3 com veto | 3,031 | 0,900 | 2,483 | 2,77 | 0,01021 |
| 26/11, 4 com veto | 2,403 | 0,877 | 2,245 | 3,53 | — |
| 26/11, 4 sem veto | 2,121 | 0,861 | 2,103 | 3,70 | — |
| 28/11, âncora da sequência de 4 | 3,667 | 1,000 | 2,659 | 1,00 | 0,01458 |
| 28/11, 2 com veto | 2,713 | 0,989 | 2,273 | 1,71 | 0,01302 |
| 28/11, 3 com veto | 1,973 | 0,980 | 1,981 | 2,39 | 0,01189 |
| 28/11, 4 com veto | 1,905 | 0,970 | 1,932 | 2,63 | — |
| 28/11, 4 sem veto | 1,360 | 0,963 | 1,661 | 3,75 | — |

Em 26/11 a fração de MAD em quatro quadros com veto foi 0,440 do valor da âncora, com intervalo espacial [0,435, 0,443]. Dos 117 fotossítios protegidos, zero foram alterados em qualquer variante, e nos nove fotossítios entre 0,90 e 0,98 o RMS da alteração foi 0,00149 para todas as fusões. O clipping RGB permaneceu em 0,0021%. Em 28/11 a sequência de quatro teve zero fotossítios da âncora acima de 0,90. Seu último auxiliar deslocou-se (1,91, −1,75) fotossítio e recebeu veto duro em 22,4% dos sítios válidos. A redução de MAD de três para quatro quadros ficou em 3,4% com veto, contra 8,8% sem veto. A cobertura de pelo menos 1,05 quadros efetivos nos prefixos de quatro foi de 99,85% e 99,76%, respectivamente. O σ Bayer condicional p50 desceu de 0,00594 para 0,00275 em 26/11 e de 0,00513 para 0,00283 na sequência de quatro de 28/11. Nos prefixos de três com veto, o erro residual normalizado contra o RAW reservado foi 1,64 e 2,05. O modelo de ruído por si só subestima a diferença observada.

Na inspeção de 26/11, os recortes `wall.png` e `color-tiles.png` mostram menos granulação cromática entre um e quatro quadros. Em `printed-text.png` as letras e os traços manuscritos continuam distinguíveis e o contorno fica um pouco mais suave. Em `figure-detail.png` os sulcos do cabelo moldado continuam visíveis, com bordas mais suaves em ambas as fusões de quatro. Em `specular.png` o reflexo mantém a forma no aro. A projeção de gradiente em relação ao RAW reservado para 1, 2 e 3 com veto ficou em 1,037, 1,015 e 0,997. A projeção da banda de textura no mesmo RAW variou de 0,709 a 0,698. Parte da redução contra a âncora acompanha a redução de grão. O ΔE76 mediano da região colorida contra a âncora foi 3,20 com veto e 3,75 sem veto no prefixo de quatro.

O ajuste do JPEG de 26/11 aceitou 97,4% das correspondências de validação, com erro mediano de 0,178 px no grid de 1280 e escala nativa 1,00004. O ΔE76 mediano de quadro no grid foi 15,16 para a âncora e 14,41 para quatro quadros com veto. Nas pranchas, o JPEG Samsung clareia o papel e as cores, aumenta o contraste local do texto e produz aparência mais marcada na textura do cabelo e do fundo. A diferença de revelação é grande o suficiente para impedir um ranking de detalhe pelo ΔE ou pela nitidez aparente.

No host Windows, a mediana de três execuções em 26/11 foi de 0,77 s, 1,84 s, 2,06 s e 2,85 s para os prefixos 1–4 com veto. O desenvolvimento de uma execução de cada prefixo ficou entre 0,89 e 1,26 s. O ensaio de quatro quadros de 28/11 foi executado uma vez por variante e levou 0,50 s, 1,33 s, 2,13 s e 2,83 s. O tempo de captura do sensor não deve ser somado a esses valores para estimar o tempo de publicação no Android.

## Quinto RAW reservado e movimento

Em 28/11, a sequência de cinco pares cobriu 133,287 ms. O quinto RAW ficou fora de todas as fusões. Os cinco pares compartilham a sessão física 0/6 e a exposição de 19,983 ms a ISO 148. Os arquivos e os hashes verificados ficam em `../s24-qa/evolution-20261128/bursts/burst-ceb62f4c-adcc-4def-bc60-81cacb377167`.

| Prefixo | MAD de luma em planos | RMSE Bayer vs. quinto | Quadros efetivos p50 |
|---|---:|---:|---:|
| Âncora | 3,640 | 0,01435 | 1,00 |
| 2 com veto | 3,373 | 0,01393 | 1,10 |
| 3 com veto | 3,151 | 0,01354 | 1,35 |
| 4 com veto | 2,957 | 0,01321 | 1,60 |
| 4 sem veto | 1,858 | 0,01104 | 3,99 |

Na cena estática de cinco, a confiança de registro foi alta e o deslocamento estimado de cada auxiliar ficou abaixo de 0,11 fotossítio. O veto descartou 23,8–26,2% dos sítios válidos. O resultado mostra perda de cobertura na cena estática. Desativar o veto tem custo conhecido no teste sintético que contém oclusão.

Uma quarta sequência física, com cinco pares e ISO 165, foi acionada durante a tentativa com uma caneta. A inspeção dos cinco JPEGs e das diferenças registradas não identificou o objeto. O percentil 99,9 da diferença absoluta de luma filtrada entre quadros ficou entre 5,76 e 5,85 níveis. Essa tentativa deixa a avaliação de ghosting físico em aberto. O teste sintético de oclusão acompanha separadamente a proteção de regiões móveis.

A instrumentação de cadência de 26/11 abrangia nove janelas de cinco segundos. A tele entregou 150–151 quadros por janela a 30,01 fps, com intervalo mediano de 33,322 ms e zero perdas reportadas. A chegada do RAW teve mediana de 52,6–54,7 ms nas séries somente RAW e 95,9–96,1 ms no modo pareado. O JPEG pareado chegou em 119,5–120,2 ms de mediana. Nas janelas de cadência, a chegada de um JPEG é registrada pelo timestamp. Nos bursts retidos, o conteúdo dos dois arquivos de cada par é verificado por SHA-256 e EXIF. A distância de foco por quadro não foi registrada nesses manifestos. A próxima captura de objeto móvel precisa mostrar o objeto e seu deslocamento nos próprios arquivos.
