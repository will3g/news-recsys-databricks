"""App Streamlit: mostra as recomendações que o Job do Databricks gravou na tabela gold.

Lê o Lakehouse pelo SQL warehouse e chama o serving endpoint do modelo, com os secrets do
Databricks (Streamlit Cloud ou app/.streamlit/secrets.toml; modelo em secrets.toml.example).
"""

import time

import pandas as pd
import requests
import streamlit as st
from databricks import sql
from sklearn.feature_extraction.text import TfidfVectorizer

st.set_page_config(page_title="Recomendação de notícias", page_icon="📰", layout="wide")

try:
    CFG = st.secrets["databricks"]
except Exception:  # sem secrets.toml ou sem a seção [databricks]
    st.error("Configure o Databricks em app/.streamlit/secrets.toml (modelo: secrets.toml.example).")
    st.stop()


def texto(titulo: str) -> str:
    return titulo.replace("$", r"\$")  # "R$ 10" não pode virar fórmula no Markdown


def cards(materias: pd.DataFrame) -> None:
    for linha in range(0, len(materias), 3):
        for coluna, m in zip(st.columns(3), materias.iloc[linha : linha + 3].itertuples()):
            with coluna, st.container(border=True):
                if m.image_url:
                    st.image(m.image_url, width="stretch")
                st.markdown(f"**[{texto(m.title)}]({m.url})**")
                st.caption(m.section)


@st.cache_data(ttl=600)
def carregar(consulta: str) -> pd.DataFrame:
    """Roda a consulta no SQL warehouse do Databricks."""
    with sql.connect(
        server_hostname=CFG["server_hostname"],
        http_path=CFG["http_path"],
        access_token=CFG["access_token"],
    ) as conn:
        return pd.read_sql(consulta.format(schema=CFG["schema"]), conn)


ENDPOINT = CFG["schema"].replace("_", "-")  # mesma regra do Terraform (infra/serving)


def recomendar_online(user_id: str) -> pd.DataFrame:
    """Chama o serving endpoint (@champion): o top-10 é calculado na hora."""
    resposta = requests.post(
        f"https://{CFG['server_hostname']}/serving-endpoints/{ENDPOINT}/invocations",
        headers={"Authorization": f"Bearer {CFG['access_token']}"},
        json={"dataframe_records": [{"user_id": user_id}]},
        timeout=120,
    )
    resposta.raise_for_status()
    return pd.DataFrame(resposta.json()["predictions"])


S = "workspace.{schema}"
usuarios = carregar(f"SELECT * FROM {S}.silver_users")
recs = carregar(f"SELECT * FROM {S}.gold_recommendations")
historico = carregar(
    f"SELECT c.*, a.title, a.section FROM {S}.silver_clicks c JOIN {S}.bronze_articles a USING (url)"
)
metricas = carregar(f"SELECT * FROM {S}.model_metrics")
materias = carregar(f"SELECT url, title, section, image_url, published_at FROM {S}.bronze_articles")

st.title("📰 Recomendação de notícias")
st.caption("Matérias reais do O Globo · leitores e cliques sintéticos · modelo treinado no Databricks")
st.caption(f"Dados: Lakehouse (workspace.{CFG['schema']})")

aba_recs, aba_online, aba_perfil, aba_modelo = st.tabs(
    ["Recomendações (Tabela Gold)", "Recomendações (Serving Endpoints)", "Monte seu perfil", "Modelo"]
)

with aba_recs:
    rotulos = {u.user_id: f"{u.user_id} · {u.persona}" for u in usuarios.itertuples()}
    usuario = st.selectbox("Leitor", sorted(set(recs["user_id"])), format_func=rotulos.get)
    esquerda, direita = st.columns([1, 2], gap="large")

    with esquerda:
        st.subheader("Leu")
        lidas = historico[historico["user_id"] == usuario].sort_values("event_ts", ascending=False)
        st.bar_chart(lidas["section"].value_counts(), horizontal=True, height=200)
        for m in lidas.head(8).itertuples():
            st.markdown(f"- [{texto(m.title)}]({m.url}) · `{m.section}`")

    with direita:
        st.subheader("Recomendado")
        top = recs[recs["user_id"] == usuario].sort_values("rank")
        st.caption(f"modelo @champion versão {top['model_version'].iloc[0]}")
        cards(top)

with aba_online:
    st.caption(f"Mesmo modelo @champion, calculado na hora pelo serving endpoint `{ENDPOINT}` "
               "(a aba Tabela Gold mostra o que o Job pré-calculou).")
    leitor = st.selectbox("Leitor", sorted(set(recs["user_id"])), format_func=rotulos.get, key="online")
    if st.button("Chamar endpoint"):  # botão: cada interação no Streamlit roda o script de novo
        inicio = time.perf_counter()
        try:
            online = recomendar_online(leitor)
        except Exception as erro:  # endpoint ainda não criado ou acordando (scale to zero)
            st.warning(f"O endpoint não respondeu ({type(erro).__name__}: {str(erro)[:200]}). "
                       "Ele já foi criado? Parado, a 1ª chamada pode levar alguns minutos: tente de novo.")
        else:
            st.caption(f"{time.perf_counter() - inicio:.1f} s · {len(online)} recomendações")
            cards(online.sort_values("rank").merge(materias, on="url"))

with aba_perfil:
    st.caption("Leitor novo (sem cliques): recomendação calculada na hora pelo conteúdo + recência, "
               "como a parte de conteúdo do modelo híbrido.")
    materias = materias.sort_values("published_at", ascending=False).reset_index(drop=True)
    lidas = st.multiselect("Matérias que você leu", materias.index, format_func=materias["title"].get)
    if lidas:
        T = TfidfVectorizer().fit_transform(materias["title"] + " " + materias["section"])
        publicada = pd.to_datetime(materias["published_at"], utc=True, format="mixed")
        idade_h = (publicada.max() - publicada).dt.total_seconds().to_numpy() / 3600
        score = (T @ T[lidas].mean(axis=0).T).A1 * 0.5 ** (idade_h / 24)  # parecida × recente
        score[lidas] = 0  # não recomenda o que já leu
        cards(materias.iloc[score.argsort()[::-1][:9]])

with aba_modelo:
    st.subheader("Treinos registrados (tabela model_metrics)")
    st.dataframe(metricas.sort_values("avaliado_em", ascending=False), hide_index=True)
    st.caption("O vencedor só vira @champion se o NDCG@10 dele superar o do campeão atual.")
