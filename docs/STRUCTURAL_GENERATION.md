# Seleção e condicionamento estrutural da difusão 4×

O controle de consistência melhorou a semelhança perceptiva em fotografias com degradação conhecida. No melhor resultado do alvo impresso ainda houve três trocas em 61 caracteres, incluindo `260` por `200`. A inspeção dos três recortes reais da tele do S24 mostrou granulação colorida, padrões de blocos e baixa estabilidade entre sementes. A difusão continua como experimento de bancada.

## Protocolo

Reutilizamos as saídas reais do CompVis LDM 4× para 12 e 50 passos DDIM, sementes 193 e 817. Conferimos a revisão `0b55ddf931a8e3a1b426b3a50ddcf325ff84f668`, os hashes de pesos e configurações registrados e os hashes dos PNGs de cada candidato. São sete recortes com referência de alta resolução e redução bicúbica conhecida. Cinco já estavam no laboratório, incluindo a libélula de André Karwath, escrita, gramíneas, pelo e um rosto. Os outros dois são o chart de transcrição e o novo alvo analítico de oclusão. Os três recortes sem referência vêm da mesma revelação MHC/Wiener/GainMap do S24. As entradas RGB têm lado de 32 ou 64 px e saídas de 128 ou 256 px. Cada método usa a mesma entrada, dimensão e enquadramento. [Ensaio original do HorizonCam](OFFDEVICE_RAW_AI.md) · [Checkpoint CompVis, Apache-2.0](https://huggingface.co/CompVis/ldm-super-resolution-4x-openimages/tree/0b55ddf931a8e3a1b426b3a50ddcf325ff84f668) · [Artigo do LDM](https://arxiv.org/abs/2112.10752) · [Libélula, CC BY-SA 2.5](https://commons.wikimedia.org/wiki/File:Sympetrum_flaveolum_-_side_(aka).jpg)

1. O controle é a bicúbica. Foram medidas a saída integral de cada uma das quatro amostras e as misturas RGB de 25%, 50% e 75% de cada amostra com o controle.
2. A classificação automática dá menor custo ao menor erro de redução, à proximidade dos gradientes da entrada ampliada e à concordância dos gradientes entre sementes no mesmo número de passos. Os pesos fixos são 1, 6 e 2. Como há apenas duas sementes por passo, o termo de concordância é igual para as duas sementes daquele passo e só afeta a escolha entre 12 e 50.
3. A fusão mascarada retém o resíduo de luminância em alta frequência de menor módulo que todas as sementes do passo escolhidas sustentam com o mesmo sinal. A variação local da entrada dá suporte ao resíduo. Uma barreira suave reduz sua aplicação junto a bordas fortes. O método opera sem detector de objetos, rostos ou texto.
4. A projeção usa a decomposição em espaço imagem e espaço nulo do DDNM em uma operação sobre o RGB já decodificado. Para candidatos ou misturas `z` e observação reduzida `y`, calcula `z + A⁺(y - Az)`. O operador `A` representa a redução bicúbica linear em float, com os coeficientes separáveis medidos por impulsos no Pillow. Incluímos a própria bicúbica projetada para isolar o efeito da correção. O DDNM aplica a restrição durante a difusão reversa. [Wang, Yu e Zhang, DDNM, §§ 2.2 e 3.1](https://arxiv.org/html/2212.00490)
5. O programa grava as 30 alternativas por recorte antes de abrir a referência de avaliação. Seleção, máscaras e reconstrução recebem somente a entrada e as amostras. A transcrição e as coordenadas das regiões entram só na avaliação. As imagens de avaliação já haviam sido examinadas na bancada para definir as regiões. As porcentagens e o ranking são heurísticos, sem ajuste por cena e sem conjunto independente de calibração. O histórico de treino do checkpoint tem cobertura desconhecida para as imagens públicas.

O relatório mede SSIM, PSNR e LPIPS Alex sobre RGB de 8 bits e registra a concordância de bordas Canny com tolerância de 2 px. O escore de bordas mede a proximidade entre pontos nos dois sentidos. A densidade de bordas pode inflar o resultado em texturas densas e o método deixa a topologia sem teste. No alvo impresso o CER normaliza caixa e espaços antes da distância de Levenshtein com Tesseract 5.5.4 e pesos ingleses verificados por hash. Os pares de sementes têm métricas de concordância próprias, sem usar referência como alvo. [LPIPS, Zhang et al.](https://arxiv.org/abs/1801.03924) · [Pesos Tesseract](https://github.com/tesseract-ocr/tessdata_fast/tree/87416418657359cb625c412a48b6e1d6d41c29bd)

## Resultados com referência

Média simples dos sete recortes. As intensidades abaixo usam o candidato escolhido pelo ranking. O relatório guarda os quatro candidatos e todas as intensidades.

| Método | SSIM ↑ | LPIPS ↓ | F1 de bordas ↑ |
|---|---:|---:|---:|
| Bicúbica | 0,753 | 0,385 | 0,879 |
| Bicúbica projetada | 0,778 | 0,363 | 0,873 |
| Mistura direta 25% | 0,769 | 0,265 | 0,897 |
| Mistura direta 50% | 0,772 | 0,196 | 0,912 |
| Mistura direta 75% | 0,764 | 0,163 | 0,921 |
| Difusão integral selecionada | 0,747 | 0,154 | 0,926 |
| Difusão selecionada, projeção após mistura de 50% | 0,796 | 0,187 | 0,896 |
| Difusão integral selecionada e projetada | 0,779 | 0,134 | 0,930 |
| Resíduo mascarado 100% | 0,773 | 0,253 | 0,895 |
| Resíduo mascarado 100% e projetado | 0,796 | 0,239 | 0,884 |

A projeção integral melhorou o LPIPS em seis dos sete recortes frente ao candidato integral, com regressão no alvo de transcrição (0,061 → 0,067). O ranking escolheu 12 passos em todos os dez recortes e encontrou a amostra com menor LPIPS em apenas um dos sete recortes pareados. A comparação das sementes no alvo impresso dá F1 de 0,997 mesmo com leitura ruim. Na grama de 50 passos, o F1 entre sementes é 0,974 enquanto o SSIM é 0,383. A combinação expõe a baixa capacidade do F1 de detectar diferenças de microestrutura densa.

| Caso | LPIPS bicúbica / projeção só da bicúbica / difusão integral projetada | Observação visual em escala nativa |
|---|---:|---|
| Libélula | 0,346 / 0,315 / 0,130 | A difusão desenha nervuras mais nítidas. A projeção mantém melhor as linhas escuras, com F1 de 0,908 na região de nervuras fracas contra 0,825 na bicúbica. Algumas junções alaranjadas e contornos finos ainda diferem da referência. |
| Grama | 0,546 / 0,547 / 0,256 | A difusão cria material visualmente plausível, com folhas e filamentos de forma diferente da referência. O SSIM da projeção integral cai de 0,493 na bicúbica para 0,457. |
| Pelo | 0,467 / 0,409 / 0,179 | O pelo ganha textura. O brilho no olho e a distribuição de fios e bigodes diferem da referência. |
| Rosto | 0,354 / 0,318 / 0,092 | O F1 de olhos e boca sobe de 0,846 a 0,929. Há suavização de pele e mudanças nos detalhes dos olhos e dos dentes, de modo que a semelhança global deixa a preservação de identidade em aberto. |

### Geometria e impressão

O alvo analítico tem três linhas de 2, 3 e 5 px atrás de uma barra opaca, cujos limites laterais de raster têm coordenadas efetivas 115,5 e 143,5 px. A posição e o contraste vêm do raster criado antes de qualquer amostragem. O teste mede o desvio do pico do gradiente horizontal nos dois limites, o contraste das porções visíveis e o aparecimento de bordas na área interna da barra com margem de 6 px. Todos os métodos passaram por esse controle de oclusão em particular, inclusive a bicúbica, com zero bordas detectadas no interior.

| Alvo analítico | Contraste das linhas visíveis em níveis de 8 bits, fina / média / grossa | Cobertura do limite / desvio P95 | F1 global |
|---|---:|---:|---:|
| Referência | 150 / 150 / 150 | 97% / 0 px | 1,000 |
| Bicúbica | 57 / 81 / 114 | 89% / 4 px | 0,999 |
| Difusão integral selecionada | 106 / 117 / 138 | 100% / 3 px | 1,000 |
| Difusão integral e projetada | 112 / 127 / 144 | 100% / 3 px | 0,989 |
| Resíduo mascarado 100% e projetado | 87 / 116 / 156 | 98% / 4 px | 0,812 |

A difusão recuperou contraste das partes visíveis e adicionou granularidade aos traços. A projeção intensificou o contraste e adicionou contornos falsos próximos às linhas e à barra. A precisão Canny caiu de 1,000 no controle para 0,683 no resíduo mascarado e projetado. O teste unitário injeta uma linha em uma imagem plana e confirma que a linha pode sobreviver à projeção enquanto a redução em float coincide com a observação. Isso limita o uso da consistência como teste de integridade geométrica.

No chart impresso, o OCR da referência devolveu 0/61 edições. A bicúbica teve 18/61 (29,5%), a amostra integral selecionada 16/61 (26,2%), a mescla direta de 25% 8/61 (13,1%) e a versão mascarada e projetada a 25% 4/61 (6,6%). O menor CER observado entre as alternativas foi 3/61 (4,9%) com mistura projetada de 25%, escolhida retrospectivamente para relatar o melhor resultado do chart. Nessa imagem o OCR ainda leu `A17` como `AL7` e `PIXEL 260` como `PIMEL 200`. A aparência de letras mais nítidas e a redução de CER deixam erros em números e palavras.

### Tele real e custo

Os três recortes do S24 vieram da mesma imagem MHC, sem um segundo enquadramento de referência. Na impressão o crop apresentou ruído de cor e nenhum glifo legível para validação. No objeto, a projeção reforçou um padrão quadriculado de crominância. Para 12 passos, o F1 entre as duas sementes foi 0,414, 0,434 e 0,735. O erro médio de reduzir a difusão integral projetada ficou em 0,014, 0,046 e 0,984 nível de 8 bits. O último recorte exigiu recorte de gamut em 5,3% dos valores de canal antes de codificar. A pequena diferença na redução demonstra conformidade com um operador bicúbico escolhido para este experimento. Para o MHC, desfoque óptico, ruído e revelação continuam sem modelo de formação pareado.

No Windows com CPU FP32, PyTorch 2.15.0+cpu e quatro threads, cada amostra de difusão registrada custou 2,17–26,27 s. Gerar as quatro amostras de cada recorte serialmente somou 18,32–66,38 s. A nova inferência do alvo analítico foi de 7,38–23,13 s por amostra. A seleção e a geração de todas as alternativas levaram cerca de 59 ms por recorte na mediana do host na primeira execução, incluindo a construção da projeção e excluindo inferência, métricas e disco. O maior resíduo da projeção antes de limitar e quantizar o RGB ficou abaixo de 0,00010 nível de 8 bits. A latência do disparo à galeria segue sem medida neste ensaio.

## Reprodução

Use os diretórios privados do laboratório e um destino novo. Os comandos pressupõem o Python do laboratório com NumPy, Pillow, SciPy, scikit-image, PyTorch CPU, Torchvision, LPIPS 0.1.4, Diffusers 0.35.2 e tesserocr 2.13.0. O modelo e o OCR têm a mesma proveniência do ensaio original. Os PNGs, as sementes, a máscara, as pranchas e o relatório ficam sob `$struct`.

```powershell
$py = '../restoration-venv/Scripts/python.exe'
$lab = '../s24-qa/offdevice-lab'
$struct = '../s24-qa/evolution-20261128/structure-replay'
$env:PYTHONPATH = (Resolve-Path "$lab/diffusion-deps").Path + ';' + (Resolve-Path "$lab/ocr-deps").Path
$env:OPENBLAS_NUM_THREADS = '4'

& $py -m unittest discover -s tools/model -p test_structural_generation.py -v
& $py tools/model/structural_generation.py chart --out "$struct/geometry-source"
& $py tools/model/offdevice_diffusion.py --model "$lab/ldm-weights" --cases "$struct/geometry-source/cases.json" --out "$struct/geometry-diffusion" --steps 12 50 --seeds 193 817 --threads 4
& $py tools/model/structural_generation.py bench --runs "$lab/ldm-v1" "$lab/ldm-extra" "$struct/geometry-diffusion" --out "$struct/benchmark" --tessdata "$lab/tessdata" --threads 4
```

A execução final contém `../s24-qa/evolution-20261128/structure/benchmark-v2/report.json`. A inspeção visual conferiu as pranchas de libélula, texto, oclusão, vegetação, pelo, rosto e os três recortes MHC. As duas primeiras execuções produziram os mesmos hashes nos 300 PNGs, os mesmos rankings e as mesmas métricas. Os sete testes focados cobrem o diretório de saída, o operador, a independência da ordem no ranking, o veto da máscara, bordas falsas, a geometria do alvo e a retenção de detalhe inventado que passa no teste de consistência. A validação cega, mais sementes por passo, pares ópticos independentes do S24 e medições de produção continuam pendentes.
