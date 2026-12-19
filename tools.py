import requests
from langchain_core.tools import tool
from langsmith.prompt_cache import prompt_cache_singleton
from openai import OpenAI
from pymilvus import MilvusClient

from config import LLM_API_KEY, EMBEDDING_URL, EMBEDDING_API_KEY, MILVUS_TOKEN, MILVUS_URL, DEEPSEEK_API_KEY

COLLECTION = "wiki_docs"
EMBED_MODEL = "qwen3.7-text-embedding"

@tool
def web_search(query: str) -> dict:
    """
    根据query中的关键词在搜索引擎中搜索最新消息，会返回一个包含搜索结果的字典
    :param query:搜索关键词，每个关键词用空格隔开，query 中的搜索语法会原样传递给搜索服务
    :return:返回一个包含搜索结果的dict
    """
    response = requests.post(
        "https://api.deepseek.com/v1/tools/search",
        headers={"Authorization": f"Bearer {DEEPSEEK_API_KEY}"},
        json={
            "query": query,
            "count": 10,
            "need_content": False,
        },
        timeout=60,
    )
    response.raise_for_status()
    # for result in response.json()["results"]:
    #     print(result["title"], result["url"])
    #     print(result["summary"])
    return response.json()

@tool
def web_fetch(url: str) -> dict:
    """
    抓取网页内容
    :param url:要抓取的网页地址，长度不超过 8192，必须为含 host 的 HTTP/HTTPS URL，且不能携带用户名或密码。
    :return:网页dict
    """
    response = requests.post(
        "https://api.deepseek.com/v1/tools/fetch",
        headers={
            "Authorization": f"Bearer {DEEPSEEK_API_KEY}",
        },
        json={"url": url},
    )
    response.raise_for_status()

    # page = response.json()
    # print(page["title"])
    # print(page["content"])

    return response.json()

@tool
def kb_search(query: str, source: str | None = None, topk: int = 5) -> list:
    """
    在知识库中执行语义检索，返回与查询最相似的文档片段。
    :param query:待检索的查询文本（用户输入的自然语言问题或关键字）。
    :param source:可选的来源过滤条件，用于限定只在指定来源（如某个知识库、文档集、站点等）内进行检索。
    :param topk:返回的最相似结果数量，默认返回前 5 条。必须为正整数。
    :return:一个列表，每个元素为一个字典，若未检索到结果，则返回空列表。
    """
    ec = OpenAI(api_key=EMBEDDING_API_KEY, base_url=EMBEDDING_URL)
    qvec = ec.embeddings.create(model=EMBED_MODEL, input=[query]).data[0].embedding
    client = MilvusClient(uri=MILVUS_URL, token=MILVUS_TOKEN, timeout=30)
    client.load_collection(COLLECTION)
    kwargs = {}
    if source:
        kwargs["filter"] = f'source == "{source}"'
    hits = client.search(
        collection_name=COLLECTION,
        data=[qvec],
        anns_field="vector",
        limit=topk,
        output_fields=["text", "title", "source", "path", "heading"],
        search_params={"metric_type": "COSINE"},
        **kwargs,
    )[0]
    return [{"score": h["distance"], **h["entity"]} for h in hits]

@tool
def read_file(file):
    """
    读取文件内容
    :param file:
    :return:
    """
    pass

TOOLS = [web_search, web_fetch, kb_search]
