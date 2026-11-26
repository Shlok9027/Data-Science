from langchain_community.document_loaders import TextLoader
from langchain_core.prmopts import ChatpromptTemplate



data = TextLoader("document loaders/notes.txt")

docs = data.load()

# print(docs[0].page_content)

print(len(docs))