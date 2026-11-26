from langchain_community.document_loaders import PyPDFLoader, pdf_loader
data = PyPDFLoader("document loader/mlpdf.pdf")


docs = data.load()

print(docs[1])